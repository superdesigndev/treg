"""HTTP adapter for `/tasks/{call_id}`: the task an async call started, for the team that made it.

`POST` with the call's answer as the body reads the submission and makes no provider call; `GET`
makes one poll through `run_call`, the call road `/call/` itself uses
(docs/context/interface/api.md, "Async tasks").
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from ..application import tasks as tasks_app
from ..application.call.resolve import END_USER_HEADER
from ..application.call.run import CallEnded
from ..application.call.types import CallerSnapshot
from ..infra import org_traffic
from . import call_request
from .call import call_caller, enter_call, note_call_exit

app = APIRouter()
router = app


def _answer(view: dict) -> Response:
    response = Response(tasks_app.encode(view), media_type="application/json",
                        headers={"Cache-Control": "no-store"})
    if wait := tasks_app.retry_after(view):
        response.headers["Retry-After"] = wait
    return response


def _refused(status: int, error: str, call_id: str, message: str) -> Response:
    return Response(tasks_app.encode({"detail": {"error": error, "call_id": call_id, "message": message}}),
                    status_code=status, media_type="application/json",
                    headers={"X-Treg-Error": "1", "Cache-Control": "no-store"})


async def _task(call_id: str, request: Request, caller: CallerSnapshot):
    return await tasks_app.find(call_id, caller.org_id, caller.membership.pinned_tags,
                                request.headers.get(END_USER_HEADER))


def _not_found(call_id: str) -> Response:
    return _refused(404, "task_not_found", call_id,
                    f"this team has no async task for call id {call_id}")


@app.post("/tasks/{call_id}")
async def task_submission(call_id: str, request: Request,
                          caller: CallerSnapshot = Depends(call_caller)) -> Response:
    """Read the task an async call's answer names. The body is that answer, as received."""
    task = await _task(call_id, request, caller)
    if task is None:
        return _not_found(call_id)
    body = await request.body()
    if not tasks_app.same_submission(task, body):
        return _refused(409, "submission_mismatch", call_id,
                        f"the body is not the answer treg relayed for call id {call_id}")
    return _answer(tasks_app.submission_view(task, body))


@app.get("/tasks/{call_id}")
async def task_look(call_id: str, request: Request,
                    caller: CallerSnapshot = Depends(call_caller)) -> Response:
    """Poll the task once, as the team, and read the answer with the task's descriptor."""
    enter_call(request, caller)
    relayed, client, options = call_request.split(request.headers.raw)
    try:
        looked = await tasks_app.look(call_id, caller, request.app.state.http, relayed=relayed,
                                      origin=call_request.origin(request), client=client, options=options,
                                      traffic=org_traffic.of(request.scope))
    except tasks_app.TaskNotFound:
        return _not_found(call_id)
    except tasks_app.TaskNotPollable:
        return _refused(409, "task_not_pollable", call_id,
                        f"the answer to call id {call_id} named no task to poll")
    except CallEnded as exc:
        note_call_exit(request, exc)
        raise exc.__cause__ from None
    if looked.refused:
        note_call_exit(request, looked.refused)
    else:
        request.state.call_ref = looked.call_ref
    return _answer(looked.view)
