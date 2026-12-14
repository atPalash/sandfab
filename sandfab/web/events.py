import asyncio
import json

from fastapi import (
    FastAPI,
    Query,
    Request,
)
from fastapi.responses import StreamingResponse

from sandfab.engine.pipelines import Pipelines
from sandfab.web.snapshots import snapshot


class EventHub:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()

    def notify(self) -> None:
        for q in list(self._subscribers):
            if not q.full():
                try:
                    q.put_nowait(True)
                except asyncio.QueueFull:
                    pass

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=4)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)


def register(app: FastAPI, hub: EventHub, pipelines: Pipelines):
    @app.get("/api/events")
    async def sse_events(request: Request, once: bool = Query(default=False)):
        async def event_stream():
            q = hub.subscribe()
            try:
                payload = json.dumps(snapshot(pipelines))
                yield f"data: {payload}\n\n"
                if once:
                    return
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        await asyncio.wait_for(q.get(), timeout=15.0)
                        payload = json.dumps(snapshot(pipelines))
                        yield f"data: {payload}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                hub.unsubscribe(q)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
