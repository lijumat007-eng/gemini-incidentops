import uuid
from typing import Any
import httpx

from app.config import Settings
from app.models import utc_now
from app.store.database import IncidentStore


class ServiceNowAdapter:
    """ServiceNow integration supporting both local mock mode and live PDI REST Table API."""

    def __init__(self, settings: Settings, store: IncidentStore):
        self.settings = settings
        self.store = store

    @property
    def is_pdi(self) -> bool:
        return (
            self.settings.servicenow_mode.lower() == "pdi"
            and bool(self.settings.servicenow_instance_url)
            and bool(self.settings.servicenow_user)
        )

    def _auth(self) -> tuple[str, str]:
        return (self.settings.servicenow_user, self.settings.servicenow_password)

    async def create_or_link_incident(
        self,
        short_description: str,
        description: str,
        severity: str = "1",
        existing_number: str | None = None,
        existing_sys_id: str | None = None,
    ) -> dict[str, Any]:
        if existing_number and existing_sys_id:
            await self.update_incident_state(existing_sys_id, state="2", work_note="IncidentOps ADK workflow started (In Progress).")
            return {"sys_id": existing_sys_id, "number": existing_number, "state": "2", "mode": "linked"}

        if self.is_pdi:
            url = f"{self.settings.servicenow_instance_url.rstrip('/')}/api/now/table/incident"
            payload = {
                "short_description": short_description,
                "description": description,
                "severity": severity,
                "state": "2",  # In Progress
                "work_notes": "Auto-triaged by Gemini IncidentOps ADK 2.0.",
            }
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(url, json=payload, auth=self._auth(), headers={"Accept": "application/json"})
                resp.raise_for_status()
                result = resp.json()["result"]
                return {"sys_id": result["sys_id"], "number": result["number"], "state": result.get("state", "2"), "mode": "pdi"}

        # Mock mode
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
        return {"sys_id": sys_id, "number": number, "state": "2", "mode": "mock"}

    async def query_incidents(self, query: str, fields: list[str], limit: int = 5) -> list[dict[str, Any]]:
        """New tickets for IncidentOps (PDI mode): the Table API with an encoded query."""
        if not self.is_pdi:
            return []
        url = f"{self.settings.servicenow_instance_url.rstrip('/')}/api/now/table/incident"
        params = {"sysparm_query": query, "sysparm_limit": str(limit), "sysparm_exclude_reference_link": "true"}
        if fields:
            params["sysparm_fields"] = ",".join(fields)
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, params=params, auth=self._auth(), headers={"Accept": "application/json"})
            resp.raise_for_status()
            return resp.json().get("result", [])

    async def update_incident_state(
        self, sys_id: str, state: str, work_note: str, close_code: str = "", close_notes: str = "",
    ) -> dict[str, Any]:
        """Update the ticket. Resolving (state 6) also sets the resolution code and notes, which ServiceNow
        requires for Resolved incidents."""
        if self.is_pdi:
            url = f"{self.settings.servicenow_instance_url.rstrip('/')}/api/now/table/incident/{sys_id}"
            payload = {"state": state, "work_notes": work_note}
            if state == "6":
                payload["close_code"] = close_code or "Solution provided"
                payload["close_notes"] = close_notes or work_note
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.patch(url, json=payload, auth=self._auth(), headers={"Accept": "application/json"})
                resp.raise_for_status()
                return resp.json()["result"]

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
        return {"sys_id": sys_id, "state": state, "work_notes": work_note, "mode": "mock"}

    async def create_change_request(
        self,
        incident_number: str,
        short_description: str,
        description: str,
    ) -> dict[str, Any]:
        if self.is_pdi:
            url = f"{self.settings.servicenow_instance_url.rstrip('/')}/api/now/table/change_request"
            payload = {
                "short_description": short_description,
                "description": description,
                "type": "normal",
                "state": "-5",  # New / Assess
            }
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(url, json=payload, auth=self._auth(), headers={"Accept": "application/json"})
                resp.raise_for_status()
                result = resp.json()["result"]
                return {"sys_id": result["sys_id"], "number": result["number"], "mode": "pdi"}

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
        return {"sys_id": sys_id, "number": number, "mode": "mock"}
