import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import (
    FastAPI,
    HTTPException,
    Request,
)
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from sandfab.engine.pipelines import (
    Conflict,
    Pipelines,
    ScheduleExhausted,
    StartConflict,
)
from sandfab.engine.scheduler import Scheduler
from sandfab.models import (
    PipelineDefError,
)
from sandfab.storage import definitions
from sandfab.terminal.sessions import ShellManager
from sandfab.web import events, pipelines, terminals

_STATIC_DIR = Path(__file__).resolve().parents[1] / "static"


def create_app() -> FastAPI:
    hub = events.EventHub()
    manager = Pipelines(hub.notify)
    shells = ShellManager()

    @asynccontextmanager
    async def lifespan(app):
        tasks = [
            asyncio.create_task(manager.poll()),
            asyncio.create_task(Scheduler(manager).run()),
        ]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await manager.close()
            shells.close_all()

    app = FastAPI(title="Sandfab Dashboard", lifespan=lifespan)
    app.state.pipelines = manager
    app.state.shells = shells

    async def pipeline_error(request, exc):
        status = 409
        data = {"detail": str(exc)}
        if isinstance(exc, PipelineDefError):
            status = 422
        elif isinstance(exc, definitions.MissingDefinition):
            status = 404
        elif isinstance(exc, ScheduleExhausted):
            status = 403
        elif isinstance(exc, StartConflict):
            data["needs_confirm"] = exc.needs_confirm
        return JSONResponse(status_code=status, content=data)

    for error in (
        Conflict,
        ScheduleExhausted,
        PipelineDefError,
        definitions.MissingDefinition,
    ):
        app.add_exception_handler(error, pipeline_error)

    pipelines.register(app, manager)
    terminals.register(app, manager, shells)
    events.register(app, hub, manager)

    @app.middleware("http")
    async def _static_revalidate(request: Request, call_next):
        # Static JS/CSS must revalidate (etag) so a rebuilt image reaches
        # already-open tabs on reload instead of stale cached assets.
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    if _STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    # -- SPA routes --------------------------------------------------------

    def _serve_index():
        index_path = _STATIC_DIR / "index.html"
        if not index_path.is_file():
            raise HTTPException(status_code=404, detail="UI assets not found")
        return FileResponse(index_path, media_type="text/html")

    @app.get("/")
    @app.get("/pipelines")
    @app.get("/pipelines/new")
    @app.get("/pipelines/{name}/edit")
    @app.get("/terminals")
    @app.get("/analytics")
    async def spa_routes(name: str | None = None):
        return _serve_index()

    return app
