"""
Pick up new ServiceNow tickets by polling (for a PDI, or any instance that can't call IncidentOps back).

Each cycle also reads back the linked tickets (two-way sync): a ticket resolved, closed or cancelled in ServiceNow,
or moved to another assignment group, stops the matching IncidentOps incident.

Runs in the background when SERVICENOW_MODE=pdi and alert_sources.yaml -> servicenow.poll.enabled. Each new
ticket matching the configured query is mapped (alert_mapping) and started as an incident. Starting it links the
ticket and moves it to In Progress, so the next poll doesn't see it again; incidents are also deduped on the
ticket's sys_id. POST /api/servicenow/poll runs one poll on demand.
"""
import asyncio
import logging
from typing import Any, Awaitable, Callable

from app.tools.alert_mapping import AlertMappingError, AlertSourceConfig, get_path
from app.tools.servicenow_adapter import format_servicenow_error

logger = logging.getLogger(__name__)

_HISTORY_EXTRA_FIELDS = (
    "state",
    "close_code",
    "close_notes",
    "resolved_at",
    "sys_created_on",
    "sys_updated_on",
    "sys_updated_by",
)
_FINISHED_STATES = {"6", "7", "8"}


class ServiceNowPoller:
    def __init__(
        self, adapter: Any, source: AlertSourceConfig, start: Callable[[str, dict[str, Any]], Awaitable[Any]],
        sync: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
        import_finished: Callable[[str, dict[str, Any]], Awaitable[Any]] | None = None,
    ):
        self.adapter = adapter
        self.source = source
        self.start = start  # (source_name, payload) -> started incident
        self.sync = sync  # () -> changes applied from ServiceNow to linked incidents
        self.import_finished = import_finished  # (source_name, payload) -> imported terminal incident
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._history_synced: bool = False
        self.last_error: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.adapter.is_pdi and self.source.poll.enabled and self.source.poll.query)

    async def _ingest_records(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        results = []
        for record in records:
            number = str(get_path(record, "number") or "?")
            state = str(get_path(record, "state") or "").strip()
            try:
                if state in _FINISHED_STATES and self.import_finished is not None:
                    incident = await self.import_finished("servicenow", record)
                else:
                    incident = await self.start("servicenow", record)
                results.append({"ticket": number, "incident_id": incident.id, "status": incident.status.value})
            except AlertMappingError as exc:
                logger.warning("ServiceNow ticket %s skipped: %s", number, exc)
                results.append({"ticket": number, "error": str(exc)})
            except Exception as exc:  # one bad ticket must not stop the others
                logger.exception("ServiceNow ticket %s could not be started", number)
                results.append({"ticket": number, "error": f"{type(exc).__name__}: {exc}"})
        return results

    async def _fetch_and_ingest(
        self, query: str, fields: list[str], limit: int, *, history: bool = False
    ) -> list[dict[str, Any]]:
        try:
            records = await self.adapter.query_incidents(query, fields, limit)
            if history:
                finished = [r for r in records if str(get_path(r, "state") or "").strip() in _FINISHED_STATES]
                active = [r for r in reversed(records) if str(get_path(r, "state") or "").strip() not in _FINISHED_STATES]
                records = [*finished, *active]
            results = await self._ingest_records(records)
            if history:
                self._history_synced = True
            self.last_error = ""
            if hasattr(self.adapter, "mark_poll_succeeded"):
                self.adapter.mark_poll_succeeded()
            elif hasattr(self.adapter, "last_error"):
                self.adapter.last_error = ""
            return results
        except Exception as exc:
            self.last_error = format_servicenow_error(exc)
            if hasattr(self.adapter, "mark_poll_failed"):
                self.adapter.mark_poll_failed(self.last_error)
            raise

    async def poll_once(self) -> list[dict[str, Any]]:
        """One poll for new tickets. Returns what happened to each ticket found."""
        async with self._lock:
            poll = self.source.poll
            return await self._fetch_and_ingest(poll.query, poll.fields, poll.limit)

    async def sync_history(self) -> list[dict[str, Any]]:
        """Import historical and in-flight tickets assigned to our group across all states."""
        if not self.adapter.is_pdi:
            return []
        async with self._lock:
            poll = self.source.poll
            query = poll.history_query or poll.query
            if not query:
                return []
            fields = list(dict.fromkeys([*poll.fields, *_HISTORY_EXTRA_FIELDS]))
            return await self._fetch_and_ingest(query, fields, poll.history_limit, history=True)

    async def _run(self) -> None:
        while True:
            try:
                if not self._history_synced and self.source.poll.history_query:
                    found = await self.sync_history()
                else:
                    found = await self.poll_once()
                if found:
                    logger.info("ServiceNow poll: %s", found)
                if self.sync is not None:
                    changed = await self.sync()
                    if changed:
                        logger.info("ServiceNow sync: %s", changed)
                self.last_error = ""
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = format_servicenow_error(exc)
                if hasattr(self.adapter, "mark_poll_failed"):
                    self.adapter.mark_poll_failed(self.last_error)
                logger.warning("ServiceNow poll failed: %s", self.last_error)
            delay = max(120, self.source.poll.interval_sec) if self.last_error else max(5, self.source.poll.interval_sec)
            await asyncio.sleep(delay)

    def start_background(self) -> None:
        if self.enabled and self._task is None:
            self._task = asyncio.create_task(self._run())
            logger.info("ServiceNow poller started (every %ss)", self.source.poll.interval_sec)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
