"""UTC cron scheduling for the dashboard's single execution engine."""

import asyncio
import logging
import time

from croniter import croniter

from sandfab.engine.pipelines import Pipelines, StartConflict
from sandfab.storage import definitions

logger = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, pipelines: Pipelines):
        self.pipelines = pipelines
        self.due: dict[tuple[str, str], float] = {}

    def tick(self, now: float):
        pending = {}
        for definition in definitions.list_all():
            schedule = definition.schedule
            if not schedule or not schedule.enabled:
                continue
            key = (definition.name, schedule.cron)
            due = self.due.get(key)
            if due is not None and now < due:
                pending[key] = due
                continue
            try:
                pending[key] = croniter(schedule.cron, now).get_next(float)
                if due is not None:
                    self.pipelines.start(definition, scheduled=True)
            except StartConflict:
                pass  # Skip occurrences while a run is active.
            except Exception:  # Keep a failing pipeline from stopping the scheduler.
                logger.exception("Schedule failed for %s", definition.name)
        self.due = pending

    async def run(self):
        while True:
            try:
                self.tick(time.time())
            except OSError:
                logger.exception("Cannot read pipeline definitions")
            await asyncio.sleep(1)
