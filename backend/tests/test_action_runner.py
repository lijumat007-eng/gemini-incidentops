"""
Declarative fix actions (app/tools/action_runner.py): remedies say in YAML what approval does.
Offline: SQL execution against Postgres is covered by the pg_setup scenarios; here the rules around it.
"""
import asyncio
import sys

import pytest

from app.config import settings
from app.config_loader import ActionStep, ProjectRegistry, ProposalTemplate
from app.store.database import IncidentStore
from app.tools.action_runner import ActionError, ActionRunner, sql_with_named_params

VALUES = {"job_id": "AUTOSYS_FX_RECON", "business_date": "2026-11-29", "incident_id": "INC-1",
          "project_id": "p", "service_name": "s", "approver": "priya", "proposal_id": "PROP-1"}


@pytest.fixture
def runner(tmp_path):
    return ActionRunner(settings, IncidentStore(str(tmp_path / "a.db")))


def _template(*steps, **kw):
    return ProposalTemplate(executor="actions", actions=list(steps), **kw)


def test_mock_mode_renders_and_records_but_runs_nothing(runner, config_dir):
    project = ProjectRegistry(config_dir).get_project("settlement-batch")
    _, template = project.remediation.remedy("db_config_fix")
    res = asyncio.run(runner.run(project, "db_config_fix", template, dict(VALUES)))
    assert [s["name"] for s in res["steps"]] == ["log_registry_change", "repair_registry_row", "log_autosys_event", "run_job"]
    assert all(s["result"] == "not run (SCHEDULER_MODE=mock)" for s in res["steps"])
    logged = runner.list_actions("INC-1")[0]
    assert logged["action"] == "db_config_fix" and "SETTLEMENT_LEDGER_V2" in logged["command"]  # params rendered


def test_sql_values_are_bound_never_pasted():
    sql, params = sql_with_named_params("UPDATE t SET s = 'X' WHERE j = :job_id AND d = :business_date::text", VALUES)
    assert sql == "UPDATE t SET s = 'X' WHERE j = %(job_id)s AND d = %(business_date)s::text"
    assert params == {"job_id": "AUTOSYS_FX_RECON", "business_date": "2026-11-29"}
    with pytest.raises(ActionError, match="Unknown value"):
        sql_with_named_params("SELECT :nope", VALUES)


def test_http_only_to_allowed_hosts(runner, monkeypatch):
    monkeypatch.setattr(settings, "scheduler_mode", "live")
    monkeypatch.setattr(settings, "actions_allowed_hosts", "airflow.internal")
    step = ActionStep(kind="http", name="call", url="https://evil.example.com/x/{job_id}")
    with pytest.raises(ActionError, match="not in ACTIONS_ALLOWED_HOSTS"):
        asyncio.run(runner.run(None, "r", _template(step), dict(VALUES)))


def test_commands_are_off_by_default_and_refuse_unsafe_values(runner, monkeypatch):
    monkeypatch.setattr(settings, "scheduler_mode", "live")
    step = ActionStep(kind="command", name="echo", command=[sys.executable, "-c", "print('{job_id}')"])
    with pytest.raises(ActionError, match="disabled"):
        asyncio.run(runner.run(None, "r", _template(step), dict(VALUES)))

    monkeypatch.setattr(settings, "actions_allow_commands", True)
    res = asyncio.run(runner.run(None, "r", _template(step), dict(VALUES)))
    assert "AUTOSYS_FX_RECON" in res["steps"][0]["result"]
    for bad in ("x; rm -rf /", "--help", "a b", "$(id)"):
        with pytest.raises(ActionError, match="not a plain identifier"):
            asyncio.run(runner.run(None, "r", _template(step), {**VALUES, "job_id": bad}))


def test_a_failed_step_stops_the_fix(runner, monkeypatch):
    monkeypatch.setattr(settings, "scheduler_mode", "live")
    steps = [ActionStep(kind="http", name="first", url="https://nowhere.example/a"),
             ActionStep(kind="command", name="second", command=["echo", "hi"])]
    with pytest.raises(ActionError, match="first"):
        asyncio.run(runner.run(None, "r", _template(*steps), dict(VALUES)))
    assert runner.list_actions("INC-1") == []  # nothing recorded as done


def test_legacy_executor_names_still_work(runner):
    template = ProposalTemplate(executor="scheduler_force_success", diff_template="sendevent -J {job_id}")
    assert template.runs_actions and not template.actions
    res = asyncio.run(runner.run(None, "force_success", template, dict(VALUES)))
    assert res["steps"][0]["rendered"] == "sendevent -J AUTOSYS_FX_RECON"


def test_airflow_project_configures_http_actions_without_code(runner, config_dir):
    project = ProjectRegistry(config_dir).get_project("analytics-snowflake")
    _, template = project.remediation.remedy("rerun_job")
    res = asyncio.run(runner.run(project, "rerun_job", template, {**VALUES, "job_id": "AIRFLOW_DW_DAILY"}))
    rendered = res["steps"][0]["rendered"]
    assert rendered.startswith("POST {env:AIRFLOW_URL}/api/v1/dags/AIRFLOW_DW_DAILY/clearTaskInstances")
    assert res["mode"] == "mock"


def test_blocking_and_labels_come_from_config(config_dir):
    remediation = ProjectRegistry(config_dir).get_project("settlement-batch").remediation
    fs = remediation.remedy("force_success")[1]
    rerun = remediation.remedy("rerun_job")[1]
    assert fs.blocks_on_failed_precheck and not rerun.blocks_on_failed_precheck
    assert fs.approve_label == "Approve force success"
    assert ProposalTemplate(dry_run="scheduler_precheck", block_if_precheck_fails=False).blocks_on_failed_precheck is False
