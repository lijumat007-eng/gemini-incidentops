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


def test_sync_history_imports_resolved_and_adopts_in_progress_without_mutating_servicenow(client, monkeypatch):
    poller = client.app.state.servicenow_poller
    state_updates = []
    history_rows = [
        {
            "sys_id": "sn-86",
            "number": "INC0010086",
            "state": "2",
            "priority": "1",
            "short_description": "AutoSys P1 Batch Fail: AUTOSYS_EOD_SETTLEMENT exited with code 2",
            "description": "Control total mismatch. Business date 2026-12-02.",
            "sys_created_on": "2026-12-02 18:07:39",
            "sys_updated_on": "2026-12-03 12:08:25",
        },
        {
            "sys_id": "sn-82",
            "number": "INC0010082",
            "state": "6",
            "priority": "1",
            "short_description": "AutoSys P1 Batch Fail: AUTOSYS_EOD_SETTLEMENT exited with code 2",
            "description": "Control total mismatch. Business date 2026-12-01.",
            "close_code": "Solution provided",
            "close_notes": "Reverse duplicate upstream load; PR #643 and change CHG0030013.",
            "resolved_at": "2026-12-01 10:53:23",
            "sys_created_on": "2026-12-01 04:17:41",
            "sys_updated_on": "2026-12-01 10:53:23",
            "sys_updated_by": "incidentops.integration",
        },
        {
            "sys_id": "sn-99",
            "number": "INC0010099",
            "state": "8",
            "priority": "2",
            "short_description": "AutoSys Fail: AUTOSYS_FX_RECON canceled manually",
            "description": "Business date 2026-11-30.",
            "sys_created_on": "2026-11-30 09:00:00",
            "sys_updated_on": "2026-11-30 10:00:00",
        },
    ]

    async def fake_query(query, fields, limit):
        assert "assignment_group.name=IncidentOps Batch SRE" in query
        assert "close_notes" in fields and "resolved_at" in fields
        return history_rows

    async def fake_update(*args, **kwargs):
        state_updates.append((args, kwargs))
        return {}

    monkeypatch.setattr(type(poller.adapter), "is_pdi", property(lambda self: True))
    monkeypatch.setattr(poller.adapter, "query_incidents", fake_query)
    monkeypatch.setattr(poller.adapter, "update_incident_state", fake_update)

    first = asyncio.run(poller.sync_history())
    assert len(first) == 3
    assert state_updates == []  # In Progress & historical tickets must not be re-patched in ServiceNow

    by_num = {i["servicenow_number"]: i for i in client.get("/api/incidents").json()}
    assert by_num["INC0010086"]["status"] == "VOICE_BRIDGE_ACTIVE"
    assert by_num["INC0010086"]["created_at"].startswith("2026-12-02T18:07:39+00:00")
    assert by_num["INC0010082"]["status"] == "VERIFIED_RESOLVED"
    assert by_num["INC0010082"]["updated_at"].startswith("2026-12-01T10:53:23+00:00")
    assert by_num["INC0010082"]["execution"]["pr_number"] == "#643"
    assert by_num["INC0010082"]["execution"]["servicenow_change_number"] == "CHG0030013"
    assert by_num["INC0010082"]["execution"]["action_summary"] == "Solution provided"
    assert by_num["INC0010099"]["status"] == "CLOSED_EXTERNALLY"

    # Second run dedupes everything without adding duplicates.
    asyncio.run(poller.sync_history())
    assert len(client.get("/api/incidents").json()) == 3


def test_pdi_history_runs_before_showcase_seed_so_demo_is_skipped(tmp_path, monkeypatch, config_dir):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.tools.servicenow_adapter import ServiceNowAdapter

    rows = [
        {
            "sys_id": "sn-boot-86",
            "number": "INC0010086",
            "state": "2",
            "priority": "1",
            "short_description": "AutoSys P1 Batch Fail: AUTOSYS_EOD_SETTLEMENT exited with code 2",
            "description": "Business date 2026-12-02.",
            "sys_created_on": "2026-12-02 18:07:39",
        },
        {
            "sys_id": "sn-boot-82",
            "number": "INC0010082",
            "state": "6",
            "priority": "1",
            "short_description": "AutoSys P1 Batch Fail: AUTOSYS_EOD_SETTLEMENT exited with code 2",
            "description": "Business date 2026-12-01.",
            "close_code": "Solution provided",
            "close_notes": "Reversed duplicate load.",
            "resolved_at": "2026-12-01 10:53:23",
            "sys_created_on": "2026-12-01 04:17:41",
        },
    ]

    async def fake_query(self, query, fields, limit):
        return rows if "ORDERBYDESCsys_created_on" in query else []

    monkeypatch.setattr(ServiceNowAdapter, "query_incidents", fake_query)
    monkeypatch.setattr(ServiceNowAdapter, "get_tickets", lambda self, ids: asyncio.sleep(0, []))
    monkeypatch.setattr(ServiceNowAdapter, "update_incident_state", lambda *a, **k: asyncio.sleep(0, {}))
    monkeypatch.setattr(settings, "servicenow_mode", "pdi")
    monkeypatch.setattr(settings, "servicenow_instance_url", "https://dev1.service-now.com")
    monkeypatch.setattr(settings, "servicenow_user", "incidentops.integration")
    monkeypatch.setattr(settings, "servicenow_password", "pw")
    monkeypatch.setattr(settings, "seed_showcase_on_empty", True)

    with TestClient(create_app(custom_db_path=str(tmp_path / "pdi_boot.db"), config_dir=config_dir)) as c:
        incs = c.get("/api/incidents").json()
        nums = {i.get("servicenow_number") for i in incs}
        assert nums == {"INC0010086", "INC0010082"}
        assert not any(i["id"].startswith("INCOPS-DEMO-") for i in incs)


def test_pdi_unreachable_on_boot_surfaces_error_and_clears_on_recovery(tmp_path, monkeypatch, config_dir):
    import httpx
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.tools.servicenow_adapter import ServiceNowAdapter

    fail_pdi = True

    async def flaky_query(self, query, fields, limit):
        if fail_pdi:
            raise httpx.ConnectTimeout("connect timed out")
        return []

    monkeypatch.setattr(ServiceNowAdapter, "query_incidents", flaky_query)
    monkeypatch.setattr(ServiceNowAdapter, "get_tickets", lambda self, ids: asyncio.sleep(0, []))
    monkeypatch.setattr(settings, "servicenow_mode", "pdi")
    monkeypatch.setattr(settings, "servicenow_instance_url", "https://dev1.service-now.com")
    monkeypatch.setattr(settings, "servicenow_user", "incidentops.integration")
    monkeypatch.setattr(settings, "servicenow_password", "pw")

    with TestClient(create_app(custom_db_path=str(tmp_path / "pdi_down.db"), config_dir=config_dir)) as c:
        proj = c.get("/api/projects").json()
        assert "timed out" in proj["servicenow_error"]
        assert proj["servicenow_instance_url"] == "https://dev1.service-now.com"
        assert c.get("/api/health").json()["servicenow_error"] == proj["servicenow_error"]
        poll_fail = c.post("/api/servicenow/poll")
        assert poll_fail.status_code == 502 and "timed out" in poll_fail.json()["detail"]

        fail_pdi = False
        poll_ok = c.post("/api/servicenow/poll")
        assert poll_ok.status_code == 200
        assert c.get("/api/projects").json()["servicenow_error"] is None


def test_demo_trigger_falls_back_to_mock_and_surfaces_error_when_pdi_down(tmp_path, monkeypatch, config_dir):
    import httpx
    from fastapi.testclient import TestClient
    import app.tools.servicenow_adapter as sn
    from app.main import create_app
    from app.tools.servicenow_adapter import ServiceNowAdapter

    class FailingPdiClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, **kwargs):
            req = httpx.Request("POST", url)
            resp = httpx.Response(500, request=req)
            raise httpx.HTTPStatusError("Internal Server Error", request=req, response=resp)

        async def patch(self, url, **kwargs):
            req = httpx.Request("PATCH", url)
            raise httpx.ConnectTimeout("connect timed out", request=req)

        async def get(self, url, **kwargs):
            req = httpx.Request("GET", url)
            resp = httpx.Response(500, request=req)
            raise httpx.HTTPStatusError("Internal Server Error", request=req, response=resp)

    monkeypatch.setattr(sn.httpx, "AsyncClient", FailingPdiClient)
    monkeypatch.setattr(ServiceNowAdapter, "query_incidents", lambda *a, **k: asyncio.sleep(0, []))
    monkeypatch.setattr(ServiceNowAdapter, "get_tickets", lambda self, ids: asyncio.sleep(0, []))
    monkeypatch.setattr(settings, "servicenow_mode", "pdi")
    monkeypatch.setattr(settings, "servicenow_instance_url", "https://dev1.service-now.com")
    monkeypatch.setattr(settings, "servicenow_user", "incidentops.integration")
    monkeypatch.setattr(settings, "servicenow_password", "pw")

    with TestClient(create_app(custom_db_path=str(tmp_path / "pdi_intake_down.db"), config_dir=config_dir)) as c:
        resp = c.post("/api/demo/trigger?skip_voice=true")
        assert resp.status_code == 200
        inc = resp.json()
        assert inc["servicenow_number"].startswith("INC")

        health = c.get("/api/health").json()
        assert "HTTP 500" in (health["servicenow_error"] or "")
        assert health["servicenow_fallback_mock"] is True
        proj = c.get("/api/projects").json()
        assert "HTTP 500" in (proj["servicenow_error"] or "")
        assert proj["servicenow_fallback_mock"] is True

        upd = asyncio.run(
            c.app.state.graph.servicenow.update_incident_state(
                inc["servicenow_sys_id"], state="6", work_note="done", close_code="Solution provided"
            )
        )
        assert upd["mode"] == "mock"
        assert upd["state"] == "6"

        # Real PDI sys_id (not in mock_servicenow_incidents) still tries PDI and falls back cleanly on timeout.
        real_upd = asyncio.run(
            c.app.state.graph.servicenow.update_incident_state(
                "REAL_PDI_SYS_ID", state="6", work_note="done", close_code="Solution provided"
            )
        )
        assert real_upd["mode"] == "mock_fallback"
        assert "timed out" in c.app.state.graph.servicenow.last_error


def test_poll_failure_skips_slow_pdi_waits_and_exposes_status_variants(tmp_path, monkeypatch, config_dir):
    import httpx
    from fastapi.testclient import TestClient
    import app.tools.servicenow_adapter as sn
    from app.main import create_app
    from app.tools.servicenow_adapter import ServiceNowAdapter

    # Local mock mode exposes servicenow_status='mock'.
    with TestClient(create_app(custom_db_path=str(tmp_path / "local_mock.db"), config_dir=config_dir)) as c:
        assert c.get("/api/projects").json()["servicenow_status"] == "mock"
        assert c.get("/api/health").json()["servicenow_status"] == "mock"

    # When PDI polling detects HTTP 502 on boot, demo trigger and change creation fall back instantly
    # without issuing blocking outbound HTTP calls, and status switches to 'live' when poll recovers.
    fail_poll = True
    outbound_calls: list[tuple[str, str]] = []

    class TrackingClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, **kwargs):
            outbound_calls.append(("GET", url))
            if fail_poll:
                req = httpx.Request("GET", url)
                resp = httpx.Response(502, request=req)
                raise httpx.HTTPStatusError("Bad Gateway", request=req, response=resp)

            class OkResp:
                def raise_for_status(self):
                    pass

                def json(self):
                    return {"result": []}

            return OkResp()

        async def post(self, url, **kwargs):
            outbound_calls.append(("POST", url))
            raise AssertionError(f"Unexpected blocking POST to dead PDI: {url}")

    monkeypatch.setattr(sn.httpx, "AsyncClient", TrackingClient)
    monkeypatch.setattr(ServiceNowAdapter, "get_tickets", lambda self, ids: asyncio.sleep(0, []))
    monkeypatch.setattr(settings, "servicenow_mode", "pdi")
    monkeypatch.setattr(settings, "servicenow_instance_url", "https://dev1.service-now.com")
    monkeypatch.setattr(settings, "servicenow_user", "incidentops.integration")
    monkeypatch.setattr(settings, "servicenow_password", "pw")

    with TestClient(create_app(custom_db_path=str(tmp_path / "fast_fallback.db"), config_dir=config_dir)) as c:
        proj = c.get("/api/projects").json()
        assert proj["servicenow_status"] == "mock_fallback"
        assert proj["servicenow_fallback_mock"] is True
        outbound_calls.clear()

        demo = c.post("/api/demo/trigger?skip_voice=true")
        assert demo.status_code == 200
        inc = demo.json()
        assert inc["servicenow_number"].startswith("INC")

        chg = asyncio.run(
            c.app.state.graph.servicenow.create_change_request(
                incident_number=inc["servicenow_number"],
                short_description="Fix config",
                description="Diff",
                incident_sys_id=inc["servicenow_sys_id"],
            )
        )
        assert chg["mode"] == "mock_fallback"
        assert chg["number"].startswith("CHG")
        assert outbound_calls == []  # zero blocking POSTs while poller sees PDI offline

        fail_poll = False
        assert c.post("/api/servicenow/poll").status_code == 200
        recovered = c.get("/api/projects").json()
        assert recovered["servicenow_status"] == "live"
        assert recovered["servicenow_fallback_mock"] is False
        assert recovered["servicenow_error"] is None
