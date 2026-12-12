import json
import logging
import uuid
from typing import Any
import httpx

from app.config import Settings
from app.models import utc_now
from app.store.database import IncidentStore

logger = logging.getLogger(__name__)
_PDI_TIMEOUT_SEC = 5.0


def format_servicenow_error(exc: Exception) -> str:
    """Turn raw ServiceNow transport/HTTP/HTML failures into a concise, actionable status message."""
    if isinstance(exc, httpx.TimeoutException):
        return "ServiceNow PDI timed out (it may be hibernating and waking up)."
    if isinstance(exc, httpx.ConnectError):
        return "Could not reach ServiceNow PDI (instance may be offline or waking up)."
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in {502, 503, 504}:
            return f"ServiceNow PDI returned HTTP {code} (waking up or unavailable)."
        if code in {401, 403}:
            return f"ServiceNow PDI authentication/access failed (HTTP {code})."
        return f"ServiceNow PDI returned HTTP {code}."
    if isinstance(exc, ValueError):
        return "ServiceNow PDI returned an unexpected response (it may still be waking up)."
    detail = f"{type(exc).__name__}: {exc}".strip().rstrip(":")
    return f"ServiceNow PDI error ({detail})."


class ServiceNowAdapter:
    """ServiceNow integration supporting both local mock mode and live PDI REST Table API."""

    def __init__(self, settings: Settings, store: IncidentStore):
        self.settings = settings
        self.store = store
        self.last_error: str = ""
        self._poll_error: str = ""

    def mark_poll_failed(self, reason: str) -> None:
        """Remember that background/manual PDI polling failed so intake can skip waiting on a dead PDI."""
        self._poll_error = reason
        if reason and not self.last_error:
            self.last_error = reason

    def mark_poll_succeeded(self) -> None:
        """Clear PDI offline state after a successful poll."""
        self._poll_error = ""
        self.last_error = ""

    @property
    def is_pdi(self) -> bool:
        return (
            self.settings.servicenow_mode.lower() == "pdi"
            and bool(self.settings.servicenow_instance_url)
            and bool(self.settings.servicenow_user)
        )

    def _auth(self) -> tuple[str, str]:
        return (self.settings.servicenow_user, self.settings.servicenow_password)

    def _record_pdi_fallback(self, action: str, exc: Exception) -> None:
        self.last_error = format_servicenow_error(exc)
        logger.warning("ServiceNow PDI unavailable during %s (%s); using mock fallback.", action, self.last_error)

    def _is_mock_ticket(self, sys_id: str) -> bool:
        if not sys_id:
            return False
        with self.store._connect() as conn:
            return (
                conn.execute("SELECT 1 FROM mock_servicenow_incidents WHERE sys_id = ?", (sys_id,)).fetchone()
                is not None
            )

    def _mock_create_incident(
        self, short_description: str, description: str, severity: str,
        existing_number: str | None = None, *, mode: str = "mock",
    ) -> dict[str, Any]:
        with self.store._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM mock_servicenow_incidents").fetchone()[0]
            sys_id = uuid.uuid4().hex
            number = existing_number or f"INC{4092 + count}"
            now = utc_now()
            conn.execute(
                """
                INSERT INTO mock_servicenow_incidents
                (sys_id, number, short_description, description, severity, state, work_notes, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sys_id, number, short_description, description, severity, "2", "Auto-triaged by Gemini IncidentOps.", now),
            )
        return {"sys_id": sys_id, "number": number, "state": "2", "mode": mode}

    def _mock_add_work_note(self, sys_id: str, work_note: str) -> None:
        with self.store._connect() as conn:
            row = conn.execute("SELECT work_notes FROM mock_servicenow_incidents WHERE sys_id = ?", (sys_id,)).fetchone()
            if row is not None:
                conn.execute(
                    "UPDATE mock_servicenow_incidents SET work_notes = ? WHERE sys_id = ?",
                    (f"{row['work_notes']}\n[{utc_now()}] {work_note}".strip(), sys_id),
                )

    def _mock_update_incident_state(
        self, sys_id: str, state: str, work_note: str, close_code: str = "", close_notes: str = "",
        *, mode: str = "mock",
    ) -> dict[str, Any]:
        with self.store._connect() as conn:
            row = conn.execute("SELECT work_notes FROM mock_servicenow_incidents WHERE sys_id = ?", (sys_id,)).fetchone()
            prev = row["work_notes"] if row else ""
            if state == "6":
                work_note = f"{work_note} [Resolved: {close_code or 'Solution provided'}] {close_notes}".strip()
            updated_notes = f"{prev}\n[{utc_now()}] {work_note}".strip()
            conn.execute(
                "UPDATE mock_servicenow_incidents SET state = ?, work_notes = ? WHERE sys_id = ?",
                (state, updated_notes, sys_id),
            )
        return {"sys_id": sys_id, "state": state, "work_notes": work_note, "mode": mode}

    def _mock_create_change_request(
        self, incident_number: str, short_description: str, description: str, *, mode: str = "mock",
    ) -> dict[str, Any]:
        with self.store._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM mock_servicenow_changes").fetchone()[0]
            sys_id = uuid.uuid4().hex
            number = f"CHG{30001 + count}"
            conn.execute(
                """
                INSERT INTO mock_servicenow_changes
                (sys_id, number, incident_number, short_description, description, state, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (sys_id, number, incident_number, short_description, description, "Assess", utc_now()),
            )
        return {"sys_id": sys_id, "number": number, "mode": mode}

    async def create_or_link_incident(
        self,
        short_description: str,
        description: str,
        severity: str = "1",
        existing_number: str | None = None,
        existing_sys_id: str | None = None,
        existing_state: str | None = None,
    ) -> dict[str, Any]:
        if existing_number and existing_sys_id:
            if str(existing_state or "").strip() != "2":
                await self.update_incident_state(
                    existing_sys_id, state="2", work_note="IncidentOps ADK workflow started (In Progress)."
                )
            return {"sys_id": existing_sys_id, "number": existing_number, "state": "2", "mode": "linked"}

        if self.is_pdi:
            if self._poll_error:
                self.last_error = self._poll_error
                return self._mock_create_incident(
                    short_description, description, severity, existing_number, mode="mock_fallback"
                )
            url = f"{self.settings.servicenow_instance_url.rstrip('/')}/api/now/table/incident"
            payload = {
                "short_description": short_description,
                "description": description,
                "severity": severity,
                "state": "2",  # In Progress
                "work_notes": "Auto-triaged by Gemini IncidentOps ADK 2.0.",
            }
            try:
                async with httpx.AsyncClient(timeout=_PDI_TIMEOUT_SEC) as client:
                    resp = await client.post(url, json=payload, auth=self._auth(), headers={"Accept": "application/json"})
                    resp.raise_for_status()
                    result = resp.json()["result"]
                    self.last_error = ""
                    return {"sys_id": result["sys_id"], "number": result["number"], "state": result.get("state", "2"), "mode": "pdi"}
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                self._record_pdi_fallback("create_or_link_incident", exc)
                return self._mock_create_incident(short_description, description, severity, existing_number, mode="mock_fallback")

        return self._mock_create_incident(short_description, description, severity, existing_number, mode="mock")

    async def query_incidents(self, query: str, fields: list[str], limit: int = 5) -> list[dict[str, Any]]:
        """New tickets for IncidentOps (PDI mode): the Table API with an encoded query."""
        if not self.is_pdi:
            return []
        url = f"{self.settings.servicenow_instance_url.rstrip('/')}/api/now/table/incident"
        params = {"sysparm_query": query, "sysparm_limit": str(limit), "sysparm_exclude_reference_link": "true"}
        if fields:
            params["sysparm_fields"] = ",".join(fields)
        async with httpx.AsyncClient(timeout=_PDI_TIMEOUT_SEC) as client:
            resp = await client.get(url, params=params, auth=self._auth(), headers={"Accept": "application/json"})
            resp.raise_for_status()
            rows = resp.json().get("result", [])
            self.mark_poll_succeeded()
            return rows

    async def get_tickets(self, sys_ids: list[str]) -> list[dict[str, Any]]:
        """Current state of linked tickets (PDI mode): state, assignment group, resolution, who updated them."""
        if not self.is_pdi or not sys_ids:
            return []
        url = f"{self.settings.servicenow_instance_url.rstrip('/')}/api/now/table/incident"
        params = {
            "sysparm_query": "sys_idIN" + ",".join(sys_ids),
            "sysparm_fields": "sys_id,number,state,assignment_group.name,close_code,close_notes,sys_updated_by",
            "sysparm_limit": str(len(sys_ids)),
            "sysparm_exclude_reference_link": "true",
        }
        async with httpx.AsyncClient(timeout=_PDI_TIMEOUT_SEC) as client:
            resp = await client.get(url, params=params, auth=self._auth(), headers={"Accept": "application/json"})
            resp.raise_for_status()
            rows = resp.json().get("result", [])
            self.mark_poll_succeeded()
            return rows

    async def set_assignment_group(self, sys_id: str, group_name: str, work_note: str) -> dict[str, Any]:
        """Hand the ticket to another assignment group (by name), with a work note saying why."""
        if self.is_pdi and not self._is_mock_ticket(sys_id):
            base = self.settings.servicenow_instance_url.rstrip("/")
            try:
                async with httpx.AsyncClient(timeout=_PDI_TIMEOUT_SEC) as client:
                    resp = await client.get(f"{base}/api/now/table/sys_user_group",
                                            params={"sysparm_query": f"name={group_name}", "sysparm_fields": "sys_id",
                                                    "sysparm_limit": "1"},
                                            auth=self._auth(), headers={"Accept": "application/json"})
                    resp.raise_for_status()
                    found = resp.json().get("result", [])
                    if not found:
                        raise ValueError(f"ServiceNow has no assignment group named '{group_name}'")
                    resp = await client.patch(f"{base}/api/now/table/incident/{sys_id}",
                                              json={"assignment_group": found[0]["sys_id"], "work_notes": work_note},
                                              auth=self._auth(), headers={"Accept": "application/json"})
                    resp.raise_for_status()
                    self.last_error = ""
                    return {"sys_id": sys_id, "assignment_group": group_name, "mode": "pdi"}
            except (httpx.HTTPError, json.JSONDecodeError, KeyError, TypeError) as exc:
                self._record_pdi_fallback("set_assignment_group", exc)
                return self._mock_update_incident_state(
                    sys_id, state="2", work_note=f"{work_note} [Assignment group: {group_name}]", mode="mock_fallback"
                )
        return self._mock_update_incident_state(
            sys_id, state="2", work_note=f"{work_note} [Assignment group: {group_name}]", mode="mock"
        )

    async def add_work_note(self, sys_id: str, work_note: str) -> None:
        """A work note on the ticket, without changing its state."""
        if self.is_pdi and not self._is_mock_ticket(sys_id):
            url = f"{self.settings.servicenow_instance_url.rstrip('/')}/api/now/table/incident/{sys_id}"
            try:
                async with httpx.AsyncClient(timeout=_PDI_TIMEOUT_SEC) as client:
                    resp = await client.patch(url, json={"work_notes": work_note}, auth=self._auth(),
                                              headers={"Accept": "application/json"})
                    resp.raise_for_status()
                self.last_error = ""
                return
            except (httpx.HTTPError, ValueError) as exc:
                self._record_pdi_fallback("add_work_note", exc)
        self._mock_add_work_note(sys_id, work_note)

    async def update_incident_state(
        self, sys_id: str, state: str, work_note: str, close_code: str = "", close_notes: str = "",
    ) -> dict[str, Any]:
        """Update the ticket. Resolving (state 6) also sets the resolution code and notes, which ServiceNow
        requires for Resolved incidents."""
        if self.is_pdi and not self._is_mock_ticket(sys_id):
            url = f"{self.settings.servicenow_instance_url.rstrip('/')}/api/now/table/incident/{sys_id}"
            payload = {"state": state, "work_notes": work_note}
            if state == "6":
                payload["close_code"] = close_code or "Solution provided"
                payload["close_notes"] = close_notes or work_note
            try:
                async with httpx.AsyncClient(timeout=_PDI_TIMEOUT_SEC) as client:
                    resp = await client.patch(url, json=payload, auth=self._auth(), headers={"Accept": "application/json"})
                    resp.raise_for_status()
                    result = resp.json()["result"]
                    self.last_error = ""
                    return result
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                self._record_pdi_fallback("update_incident_state", exc)
                return self._mock_update_incident_state(
                    sys_id, state, work_note, close_code=close_code, close_notes=close_notes, mode="mock_fallback"
                )

        return self._mock_update_incident_state(
            sys_id, state, work_note, close_code=close_code, close_notes=close_notes, mode="mock"
        )

    async def create_change_request(
        self,
        incident_number: str,
        short_description: str,
        description: str,
        incident_sys_id: str | None = None,
    ) -> dict[str, Any]:
        if self.is_pdi and self._poll_error:
            self.last_error = self._poll_error
            return self._mock_create_change_request(
                incident_number, short_description, description, mode="mock_fallback"
            )
        if self.is_pdi and not self._is_mock_ticket(incident_sys_id or ""):
            url = f"{self.settings.servicenow_instance_url.rstrip('/')}/api/now/table/change_request"
            payload = {
                "short_description": short_description,
                "description": description,
                "type": "normal",
                "state": "-5",  # New / Assess
            }
            try:
                async with httpx.AsyncClient(timeout=_PDI_TIMEOUT_SEC) as client:
                    resp = await client.post(url, json=payload, auth=self._auth(), headers={"Accept": "application/json"})
                    resp.raise_for_status()
                    result = resp.json()["result"]
                    self.last_error = ""
                    return {"sys_id": result["sys_id"], "number": result["number"], "mode": "pdi"}
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                self._record_pdi_fallback("create_change_request", exc)
                return self._mock_create_change_request(
                    incident_number, short_description, description, mode="mock_fallback"
                )

        return self._mock_create_change_request(incident_number, short_description, description, mode="mock")
