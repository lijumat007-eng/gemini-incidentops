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

from app.tools.alert_mapping import AlertMappingError, AlertSourceConfig, map_alert

logger = logging.getLogger(__name__)


class ServiceNowPoller:
    def __init__(
        self, adapter: Any, source: AlertSourceConfig, start: Callable[[str, dict[str, Any]], Awaitable[Any]],
        sync: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
    ):
        self.adapter = adapter
        self.source = source
        self.start = start  # (source_name, payload) -> started incident
        self.sync = sync  # () -> changes applied from ServiceNow to linked incidents
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self.last_error: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.adapter.is_pdi and self.source.poll.enabled and self.source.poll.query)

    async def poll_once(self) -> list[dict[str, Any]]:
        """One poll. Returns what happened to each ticket found."""
        async with self._lock:
            poll = self.source.poll
            records = await self.adapter.query_incidents(poll.query, poll.fields, poll.limit)
            results = []
            for record in records:
                number = record.get("number", "?")
                try:
                    incident = await self.start("servicenow", record)
                    results.append({"ticket": number, "incident_id": incident.id, "status": incident.status.value})
                except AlertMappingError as exc:
                    logger.warning("ServiceNow ticket %s skipped: %s", number, exc)
                    results.append({"ticket": number, "error": str(exc)})
                except Exception as exc:  # one bad ticket must not stop the others
                    logger.exception("ServiceNow ticket %s could not be started", number)
                    results.append({"ticket": number, "error": f"{type(exc).__name__}: {exc}"})
            return results

    async def _run(self) -> None:
        while True:
            try:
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
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("ServiceNow poll failed: %s", self.last_error)
            await asyncio.sleep(max(5, self.source.poll.interval_sec))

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
