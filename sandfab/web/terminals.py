import asyncio
import json
from urllib.parse import urlparse

from anyio import CancelScope
from fastapi import (
    FastAPI,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import BaseModel

from sandfab import config
from sandfab.engine.pipelines import Pipelines
from sandfab.models import (
    is_safe_name,
)
from sandfab.states import JobStatus
from sandfab.storage import workspace
from sandfab.terminal.sessions import ShellManager


class TerminalCreateRequest(BaseModel):
    name: str | None = None


class TerminalRenameRequest(BaseModel):
    name: str


def _is_same_origin(websocket: WebSocket) -> bool:
    """Reject cross-origin browser WebSocket handshakes to protect local shells."""
    origin = websocket.headers.get("origin")
    if not origin:
        return True
    host = websocket.headers.get("host")
    if not host:
        return False
    parsed = urlparse(origin)
    return parsed.netloc.lower() == host.lower()


async def _stream(websocket, session, sub, *, shell=False):
    """Forward terminal I/O until disconnect or process exit, draining queued output."""

    async def pump_output():
        exited = asyncio.create_task(session.wait())
        chunk = None
        try:
            while True:
                if sub.overflowed:
                    await websocket.close(code=sub.close_code or 4408)
                    return
                if sub.queue.empty():
                    if exited.done():
                        return
                    chunk = asyncio.create_task(sub.queue.get())
                    await asyncio.wait(
                        (chunk, exited), return_when=asyncio.FIRST_COMPLETED
                    )
                    if not chunk.done():
                        chunk.cancel()
                        continue
                    data = chunk.result()
                else:
                    data = sub.queue.get_nowait()
                sub.bytes = max(0, sub.bytes - len(data))
                await websocket.send_text(data.decode("utf-8", errors="replace"))
        finally:
            exited.cancel()
            if chunk is not None:
                chunk.cancel()

    async def pump_input() -> None:
        async for msg in websocket.iter_text():
            try:
                parsed = json.loads(msg)
            except ValueError:
                session.write(msg.encode("utf-8"))
                continue
            if isinstance(parsed, dict):
                msg_type = parsed.get("type")
                if msg_type == "input":
                    data = parsed.get("data", "")
                    if isinstance(data, str):
                        session.write(data.encode("utf-8"))
                elif msg_type == "resize":
                    rows = int(parsed.get("rows", 0))
                    cols = int(parsed.get("cols", 0))
                    session.resize(rows, cols)
                elif msg_type == "clear" and shell:
                    session.clear_scrollback()

    tasks = [asyncio.create_task(pump_output()), asyncio.create_task(pump_input())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        with CancelScope(shield=True):
            await asyncio.gather(*tasks, return_exceptions=True)


def register(app: FastAPI, pipelines: Pipelines, shells: ShellManager):
    @app.websocket("/ws/pipelines/{name}/stages/{stage}/jobs/{job}/terminal")
    async def job_terminal_ws(websocket: WebSocket, name: str, stage: str, job: str):
        await websocket.accept()
        if not (is_safe_name(name) and is_safe_name(stage) and is_safe_name(job)):
            await websocket.close(code=4400)
            return

        run = pipelines.live.get(name)
        job_state = None
        if run is not None:
            for st in run.stages:
                if st.name == stage:
                    for jb in st.jobs:
                        if jb.name == job:
                            job_state = jb
                            break

        if job_state is None:
            # Fallback: replay on-disk log if present, then close.
            log_path = workspace.log_path(name, stage, job)
            try:
                safe_path = config.assert_contained(log_path, log_path)
                if safe_path.is_file():
                    await websocket.send_text(
                        safe_path.read_bytes().decode("utf-8", errors="replace")
                    )
                    await websocket.close(code=1000)
                    return
            except config.PathSafetyError:
                pass
            await websocket.close(code=4404)
            return

        # If job is still PENDING, wait until it starts (or is skipped/cleared).
        if job_state.status == JobStatus.PENDING and job_state.pty is None:
            await job_state.started.wait()

        pty_session = job_state.pty
        if pty_session is None:
            if job_state.log_path.is_file():
                await websocket.send_text(
                    job_state.log_path.read_bytes().decode("utf-8", errors="replace")
                )
            await websocket.close(code=1000)
            return

        # Subscribe first, then snapshot existing console.log so nothing is missed.
        sub = pty_session.subscribe()
        try:
            if job_state.log_path.is_file():
                replay = job_state.log_path.read_bytes()
                if replay:
                    await websocket.send_text(replay.decode("utf-8", errors="replace"))

            await _stream(websocket, pty_session, sub)
            try:
                await websocket.close(code=1000)
            except (WebSocketDisconnect, RuntimeError):
                return
        except WebSocketDisconnect:
            pass
        finally:
            pty_session.unsubscribe(sub)

    @app.get("/api/terminals")
    async def list_terminals():
        return {"terminals": shells.list_sessions()}

    @app.post("/api/terminals", status_code=201)
    async def create_terminal(body: TerminalCreateRequest | None = None):
        name = body.name if body else None
        try:
            session = await shells.create(name=name)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return session.to_dict()

    @app.patch("/api/terminals/{session_id}")
    async def rename_terminal(session_id: str, body: TerminalRenameRequest):
        try:
            session = shells.rename(session_id, body.name)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if session is None:
            raise HTTPException(status_code=404, detail="terminal session not found")
        return session.to_dict()

    @app.post("/api/terminals/{session_id}/restart")
    async def restart_terminal(session_id: str):
        session = await shells.restart(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="terminal session not found")
        return session.to_dict()

    @app.delete("/api/terminals/{session_id}")
    async def delete_terminal(session_id: str):
        if not shells.delete(session_id):
            raise HTTPException(status_code=404, detail="terminal session not found")
        return {"deleted": session_id}

    @app.websocket("/ws/terminals/{session_id}")
    async def interactive_terminal_ws(websocket: WebSocket, session_id: str):
        if not _is_same_origin(websocket):
            await websocket.close(code=4403)
            return
        await websocket.accept()

        session = shells.get(session_id)
        if session is None:
            await websocket.close(code=4404)
            return

        sub = session.subscribe()
        try:
            replay = session.get_scrollback()
            if replay:
                await websocket.send_text(replay.decode("utf-8", errors="replace"))

            if not session.is_alive:
                await websocket.close(code=1000)
                return

            await _stream(websocket, session, sub, shell=True)
            try:
                await websocket.close(code=1000)
            except (WebSocketDisconnect, RuntimeError):
                return
        except WebSocketDisconnect:
            pass
        finally:
            session.unsubscribe(sub)
