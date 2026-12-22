"""Inbox of finished task runs.

  GET  /api/task-inbox            newest first, with previews and the unread count
  GET  /api/task-inbox/{run_id}   the whole result
  POST /api/task-inbox/read       mark runs, or all of them, as read or unread

An inbox item is the task's own run record with `inbox_at` set; nothing is
copied. Read state lives on the server, so every browser shows the same thing.
Follows hermes-agent cron/inbox.py at fc64a5df (MIT).
"""

from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from core.database import ScheduledTask, SessionLocal, TaskRun, utcnow_naive
from src.auth_helpers import require_user

PREVIEW_CHARS = 280


class ReadBody(BaseModel):
    ids: List[str] = Field(default_factory=list, max_length=500)
    all: bool = False
    read: bool = True


def _query(db, owner: str, *columns):
    q = db.query(*columns).join(ScheduledTask, TaskRun.task_id == ScheduledTask.id)
    q = q.filter(TaskRun.inbox_at.isnot(None))
    # "" means sign-in is switched off, so there is only one user.
    return q.filter(ScheduledTask.owner == owner) if owner else q


def _item(run: TaskRun, task: ScheduledTask, *, full: bool = False) -> Dict[str, Any]:
    failed = run.status != "success"
    text = (run.error if failed else run.result) or run.result or ""
    item = {
        "id": run.id, "task_id": run.task_id, "task_name": task.name, "status": run.status,
        "failed": failed, "read": run.read_at is not None, "model": run.model or "",
        "finished_at": run.inbox_at.isoformat() + "Z",
        "session_id": task.session_id or "",
        "preview": " ".join(text.split())[:PREVIEW_CHARS],
    }
    if full:
        item["result"] = run.result or ""
        item["error"] = run.error or ""
    return item


def setup_task_inbox_routes() -> APIRouter:
    router = APIRouter(prefix="/api/task-inbox", tags=["tasks"])

    @router.get("")
    def list_inbox(
        request: Request, unread: bool = False, limit: int = Query(default=50, ge=1, le=200),
    ) -> Dict[str, Any]:
        owner = require_user(request)
        db = SessionLocal()
        try:
            q = _query(db, owner, TaskRun, ScheduledTask)
            if unread:
                q = q.filter(TaskRun.read_at.is_(None))
            rows = q.order_by(TaskRun.inbox_at.desc()).limit(limit).all()
            count = _query(db, owner, TaskRun.id).filter(TaskRun.read_at.is_(None)).count()
            return {"items": [_item(r, t) for r, t in rows], "unread": count}
        finally:
            db.close()

    @router.get("/{run_id}")
    def get_item(run_id: str, request: Request) -> Dict[str, Any]:
        owner = require_user(request)
        db = SessionLocal()
        try:
            row = _query(db, owner, TaskRun, ScheduledTask).filter(TaskRun.id == run_id).first()
            if row is None:
                raise HTTPException(404, "That result is not in the inbox")
            return _item(*row, full=True)
        finally:
            db.close()

    @router.post("/read")
    def mark_read(body: ReadBody, request: Request) -> Dict[str, Any]:
        owner = require_user(request)
        db = SessionLocal()
        try:
            q = _query(db, owner, TaskRun.id)
            if not body.all:
                q = q.filter(TaskRun.id.in_(body.ids))
            q = q.filter(TaskRun.read_at.is_(None) if body.read else TaskRun.read_at.isnot(None))
            ids = [r.id for r in q]
            for i in range(0, len(ids), 400):
                db.query(TaskRun).filter(TaskRun.id.in_(ids[i:i + 400])).update(
                    {"read_at": utcnow_naive() if body.read else None}, synchronize_session=False)
            db.commit()
            return {"changed": len(ids)}
        finally:
            db.close()

    return router
