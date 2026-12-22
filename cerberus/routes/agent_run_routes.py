"""Action log and interrupted turns.

  GET    /api/agent-runs                 recent turns, newest first
  GET    /api/agent-runs/interrupted     the turn a restart cut off in one conversation
  GET    /api/agent-runs/{run_id}        one turn with every action
  POST   /api/agent-runs/{run_id}/resume   message that carries the turn on (once)
  POST   /api/agent-runs/{run_id}/dismiss  hide the offer to carry on
  DELETE /api/agent-runs                 clear the log

Everything is limited to the caller's own turns. See src/agent_journal.py.
"""

from __future__ import annotations

import time
from datetime import timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query, Request

from core.database import AgentAction, AgentMessage, AgentRun, ChatMessage, SessionLocal, utcnow_naive
from core.middleware import require_person
from src import agent_journal
from src.agent_approval import _TTL_SECONDS
from src.auth_helpers import require_user


def _iso(value) -> Optional[str]:
    return value.isoformat() + "Z" if value else None


def _run_dict(run: AgentRun, counts: Dict[str, int]) -> Dict[str, Any]:
    timed_out = run.status == "waiting" and "expired" in counts and "waiting" not in counts
    status = "expired" if timed_out else run.status
    return {
        "id": run.id, "source": run.source, "session_id": run.session_id,
        "agent_id": run.agent_id, "model": run.model, "request": run.request or "",
        "status": status, "started_at": _iso(run.started_at), "ended_at": _iso(run.ended_at),
        "actions": sum(counts.values()), "action_counts": counts,
    }


def _action_status(action: AgentAction) -> str:
    # Nobody writes a row when a request simply times out, so work it out here.
    if action.status == "waiting" and action.started_at:
        asked = action.started_at.replace(tzinfo=timezone.utc).timestamp()
        if time.time() - asked > _TTL_SECONDS:
            return "expired"
    return action.status


def _action_dict(action: AgentAction) -> Dict[str, Any]:
    return {
        "seq": action.seq, "tool": action.tool, "effect": action.effect,
        "arguments": action.arguments or "", "output": action.output or "",
        "exit_code": action.exit_code, "status": _action_status(action),
        "started_at": _iso(action.started_at), "ended_at": _iso(action.ended_at),
    }


def _actions(db, run_id: str) -> list:
    return db.query(AgentAction).filter(AgentAction.run_id == run_id).order_by(AgentAction.seq).all()


def _own_run(db, run_id: str, owner: str) -> AgentRun:
    run = db.query(AgentRun).filter(AgentRun.id == run_id, AgentRun.owner == owner).first()
    if run is None:
        raise HTTPException(404, "That turn is not in the log")
    return run


def _spoke_since(db, session_id: str, when) -> bool:
    """A plain chat reply isn't an agent turn, so look at the messages too."""
    if when is None:
        return False
    return any(
        db.query(model.id).filter(column == session_id, model.role == "user", model.timestamp > when).first()
        for model, column in ((ChatMessage, ChatMessage.session_id), (AgentMessage, AgentMessage.thread_id))
    )


def _resolve(db, run_id: str, owner: str) -> bool:
    """Close the offer to carry on. True for exactly one caller."""
    changed = db.query(AgentRun).filter(
        AgentRun.id == run_id, AgentRun.owner == owner,
        AgentRun.status == "interrupted", AgentRun.resolved_at.is_(None),
    ).update({"resolved_at": utcnow_naive()}, synchronize_session=False)
    db.commit()
    return changed == 1


def setup_agent_run_routes() -> APIRouter:
    router = APIRouter(prefix="/api/agent-runs", tags=["agent-runs"])

    @router.get("")
    def list_runs(
        request: Request,
        limit: int = Query(default=30, ge=1, le=200),
        with_actions: bool = Query(default=True, description="Leave out turns that used no tools"),
    ) -> Dict[str, Any]:
        owner = require_user(request)
        db = SessionLocal()
        try:
            query = db.query(AgentRun).filter(AgentRun.owner == owner)
            if with_actions:
                query = query.filter(AgentRun.id.in_(db.query(AgentAction.run_id)))
            runs = query.order_by(AgentRun.started_at.desc()).limit(limit).all()
            counts: Dict[str, Dict[str, int]] = {r.id: {} for r in runs}
            for action in db.query(AgentAction).filter(AgentAction.run_id.in_(list(counts))):
                status = _action_status(action)
                counts[action.run_id][status] = counts[action.run_id].get(status, 0) + 1
            return {"runs": [_run_dict(r, counts[r.id]) for r in runs], "keep_days": agent_journal.KEEP_DAYS}
        finally:
            db.close()

    @router.get("/interrupted")
    def interrupted(request: Request, session_id: str = Query(...)) -> Dict[str, Any]:
        """Only the newest turn of a conversation counts: once the user has
        moved on, an older cut-off turn is no longer worth offering."""
        owner = require_user(request)
        db = SessionLocal()
        try:
            run = (
                db.query(AgentRun)
                .filter(AgentRun.owner == owner, AgentRun.session_id == session_id)
                .order_by(AgentRun.started_at.desc())
                .first()
            )
            if run is None or run.status != "interrupted" or run.resolved_at is not None:
                return {"run": None}
            if _spoke_since(db, session_id, run.ended_at):
                return {"run": None}
            actions = [_action_dict(a) for a in _actions(db, run.id)]
            counts: Dict[str, int] = {}
            for action in actions:
                counts[action["status"]] = counts.get(action["status"], 0) + 1
            return {"run": {**_run_dict(run, counts), "steps": actions}}
        finally:
            db.close()

    @router.get("/{run_id}")
    def get_run(run_id: str, request: Request) -> Dict[str, Any]:
        owner = require_user(request)
        db = SessionLocal()
        try:
            run = _own_run(db, run_id, owner)
            actions = [_action_dict(a) for a in _actions(db, run.id)]
            counts: Dict[str, int] = {}
            for action in actions:
                counts[action["status"]] = counts.get(action["status"], 0) + 1
            return {**_run_dict(run, counts), "steps": actions}
        finally:
            db.close()

    @router.post("/{run_id}/resume")
    def resume(run_id: str, request: Request) -> Dict[str, Any]:
        """Return the message that carries the turn on. The browser sends it as
        an ordinary message, so it goes through every usual check and approval."""
        require_person(request)
        owner = require_user(request)
        db = SessionLocal()
        try:
            run = _own_run(db, run_id, owner)
            message = agent_journal.resume_message(run, _actions(db, run.id))
            if not _resolve(db, run_id, owner):
                raise HTTPException(409, "This turn was already carried on or dismissed")
            return {"message": message, "session_id": run.session_id, "agent_id": run.agent_id}
        finally:
            db.close()

    @router.post("/{run_id}/dismiss")
    def dismiss(run_id: str, request: Request) -> Dict[str, Any]:
        require_person(request)
        owner = require_user(request)
        db = SessionLocal()
        try:
            _own_run(db, run_id, owner)
            return {"dismissed": _resolve(db, run_id, owner)}
        finally:
            db.close()

    @router.delete("")
    def clear(request: Request) -> Dict[str, Any]:
        require_person(request)
        owner = require_user(request)
        db = SessionLocal()
        try:
            ids = [r.id for r in db.query(AgentRun.id).filter(
                AgentRun.owner == owner, AgentRun.status != "running")]
            removed = agent_journal._delete_runs(db, ids)
            db.commit()
            return {"removed": removed}
        finally:
            db.close()

    return router
