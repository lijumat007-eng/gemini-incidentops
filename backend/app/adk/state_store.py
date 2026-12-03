"""
Single owner of incident state (ADK migration Phase 2, design decision D3).

Every change to an incident is an **ADK event** on that incident's ADK session (``session_id`` = incident
id) in ``SqliteSessionService``, stored in its own SQLite file next to the app DB (see sessions_db_path):

- ``commit_state(incident)`` appends an event whose ``state_delta`` carries the full incident record and a
  monotonically increasing ``incident_version``.
- ``record(...)`` appends an event that carries an audit entry (stage / actor / action / details) in
  ``custom_metadata``. The ADK event log *is* the audit trail.

After each append, the projector writes the read model the API and UI use: the ``incidents`` row (only if
its version is newer) and the ``audit_events`` row (keyed by the ADK event id, so replays don't duplicate).

Rules:
- Nothing else in the app writes ``incidents`` or ``audit_events`` (enforced by a test).
- ``rebuild_projection`` restores the read model from the ADK sessions alone.
- Callers keep the per-incident lock in IncidentWorkflowGraph; ADK sessions don't serialize two writers.
  Each append re-reads the session header first, so ADK's stale-session check never sees an old copy.
"""
import logging
import uuid
from typing import Any

from google.adk.events import Event, EventActions
from google.adk.sessions.base_session_service import GetSessionConfig
from google.adk.sessions.sqlite_session_service import SqliteSessionService

from app.models import AuditEvent, IncidentRecord, utc_now
from app.store.database import IncidentStore

logger = logging.getLogger(__name__)

APP_NAME = "incidentops"
USER_ID = "incidentops"
STATE_KEY = "incident"
VERSION_KEY = "incident_version"
AUDIT_KEY = "audit"


class IncidentStateStore:
    def __init__(self, store: IncidentStore, session_service: Any | None = None):
        self.store = store
        self.sessions = session_service or SqliteSessionService(self.sessions_db_path(store.db_path))

    @staticmethod
    def sessions_db_path(db_path: str) -> str:
        """ADK sessions live in their own file next to the app DB (e.g. incidentops_sessions.db).

        Sharing one file deadlocks: the app's blocking sqlite3 calls run on the event loop, while ADK's
        aiosqlite holds the write lock on a worker thread and needs that same loop to finish its commit."""
        from pathlib import Path

        p = Path(db_path)
        return str(p.with_name(f"{p.stem}_sessions{p.suffix or '.db'}"))

    # ------------------------------------------------------------------ writes

    async def commit_state(
        self, incident: IncidentRecord, author: str = "adk-graph", preserve_updated_at: bool = False
    ) -> int:
        """Persist the incident as the new state of its ADK session and project it. Returns the version."""
        if not preserve_updated_at or not incident.updated_at:
            incident.updated_at = utc_now()
        session = await self._session(incident.id)
        version = int(session.state.get(VERSION_KEY, 0)) + 1
        event = Event(
            invocation_id=self._invocation_id(),
            author=self._author(author),
            actions=EventActions(state_delta={
                STATE_KEY: incident.model_dump(mode="json"),
                VERSION_KEY: version,
            }),
            custom_metadata={"kind": "state", "status": incident.status.value, "stage": incident.current_stage},
        )
        await self.sessions.append_event(session, event)
        self.store.save_incident(incident, version)
        return version

    async def record(
        self,
        incident_id: str,
        stage: str,
        actor: str,
        action: str,
        details: dict[str, Any] | None = None,
    ) -> str:
        """Append an audit entry as an ADK event and project it into ``audit_events``. Returns the event id."""
        session = await self._session(incident_id)
        entry = {"stage": stage, "actor": actor, "action": action, "details": details or {}}
        event = Event(
            invocation_id=self._invocation_id(),
            author=self._author(actor),
            custom_metadata={"kind": "audit", AUDIT_KEY: entry},
        )
        await self.sessions.append_event(session, event)
        self.store.append_audit(self._audit_from_event(incident_id, event))
        return event.id

    # ------------------------------------------------------------------ reads / maintenance

    async def load(self, incident_id: str) -> IncidentRecord | None:
        """The incident as held by its ADK session (the source of truth)."""
        session = await self.sessions.get_session(
            app_name=APP_NAME, user_id=USER_ID, session_id=incident_id, config=GetSessionConfig(num_recent_events=0)
        )
        if session is None or STATE_KEY not in session.state:
            return None
        return IncidentRecord.model_validate(session.state[STATE_KEY])

    async def rebuild_projection(self) -> int:
        """Rewrite the ``incidents`` and ``audit_events`` read model from the ADK sessions. Returns the count."""
        listed = await self.sessions.list_sessions(app_name=APP_NAME, user_id=USER_ID)
        count = 0
        for meta in listed.sessions:
            session = await self.sessions.get_session(app_name=APP_NAME, user_id=USER_ID, session_id=meta.id)
            if session is None or STATE_KEY not in session.state:
                continue
            incident = IncidentRecord.model_validate(session.state[STATE_KEY])
            version = int(session.state.get(VERSION_KEY, 0))
            if not self.store.save_incident(incident, version):
                # Row exists with the same or a higher version: force it back to the session's copy.
                self.store.delete_incident(incident.id)
                self.store.save_incident(incident, version)
            for event in session.events:
                if (event.custom_metadata or {}).get("kind") == "audit":
                    self.store.append_audit(self._audit_from_event(incident.id, event))
            count += 1
        return count

    # ------------------------------------------------------------------ helpers

    async def _session(self, incident_id: str):
        session = await self.sessions.get_session(
            app_name=APP_NAME, user_id=USER_ID, session_id=incident_id, config=GetSessionConfig(num_recent_events=0)
        )
        if session is None:
            session = await self.sessions.create_session(
                app_name=APP_NAME, user_id=USER_ID, session_id=incident_id, state={}
            )
        return session

    @staticmethod
    def _invocation_id() -> str:
        return f"e-{uuid.uuid4().hex[:12]}"

    @staticmethod
    def _author(name: str) -> str:
        return (name or "system")[:120]

    @staticmethod
    def _audit_from_event(incident_id: str, event: Event) -> AuditEvent:
        from datetime import datetime, timezone

        entry = (event.custom_metadata or {}).get(AUDIT_KEY, {})
        return AuditEvent(
            event_id=event.id,
            incident_id=incident_id,
            stage=entry.get("stage", ""),
            actor=entry.get("actor", event.author),
            action=entry.get("action", ""),
            details=entry.get("details", {}),
            timestamp=datetime.fromtimestamp(event.timestamp, timezone.utc).isoformat(),
        )
