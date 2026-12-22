"""Action log for agent turns, and what to do with a turn a restart cut off.

`record()` wraps the event stream of an agent turn and writes each tool call to
the database BEFORE the tool starts, then writes how it ended. If Cerberus stops
part-way through, the next start finds the turn still marked as running and
marks it interrupted. A tool that had started but never reported back becomes
"unknown": it may or may not have taken effect, and nothing here guesses.

Nothing is ever replayed. Continuing an interrupted turn is always the user's
choice, and it starts a new turn whose message lists what was finished and what
is uncertain. That rule, and writing the action down before it runs, come from
odysseus's Harness V2 (src/agent_runtime/effect_log.py, src/agent_runtime/
durability/README.md at 49d9072, AGPL-3.0). This is a much smaller design that
uses Cerberus's own database and event stream.

Logging must never break a turn: if the database can't be written, the turn
carries on without a log.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import timedelta
from typing import Any, AsyncGenerator, Dict, List, Optional

from src.injection_guard import is_outside_source, mark_session

logger = logging.getLogger(__name__)

BOOT_ID = uuid.uuid4().hex
KEEP_DAYS = 30

_MAX_REQUEST = 500
_MAX_ARGUMENTS = 2000
_MAX_OUTPUT = 600
_MAX_PARTIAL = 4000
_HIDDEN = "[hidden]"

# Everything these tools take or return is a secret, so none of it is written.
_SECRET_TOOLS = frozenset({"vault_get", "vault_unlock", "vault_search", "manage_tokens"})

_SECRET_PAIR = re.compile(
    r"""(?ix)
    ( ["']? [\w-]* (?: api[_-]?key | token | secret | passw(?:or)?d | passphrase | authorization | cookie )
      [\w-]* ["']? \s* [:=] \s* )
    ( "(?:\\.|[^"\\])*" | '(?:\\.|[^'\\])*' | (?:Bearer|Basic)\s+[^\s,;"'}]+ | [^\s,;"'}]+ )
    """
)
_SECRET_TOKEN = re.compile(
    r"\b(?:sk-[\w-]{16,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|xox[abprs]-[\w-]{10,}|AKIA[0-9A-Z]{16}|ody_[\w-]{16,})"
    r"|(?<=[Bb]earer )[\w.~+/=-]{12,}"
)

_READ_ACTIONS = frozenset({"list", "get", "search", "read", "view", "show", "status", "list_events", "list_calendars"})

_shutting_down = False


def begin_shutdown() -> None:
    """Turns cancelled from here on were cut off by the restart, not by a person."""
    global _shutting_down
    _shutting_down = True


def hide_secrets(text: Any) -> str:
    out = _SECRET_PAIR.sub(lambda m: m.group(1) + _HIDDEN, str(text or ""))
    return _SECRET_TOKEN.sub(_HIDDEN, out)


def _short(text: Any, limit: int) -> str:
    # Hide first: cutting first could leave half a key that no longer matches.
    out = hide_secrets(text).strip()
    return out if len(out) <= limit else out[: limit - 1] + "…"


def effect_of(tool: str, arguments: str) -> str:
    """"reads" when the call can't change anything, otherwise "changes"."""
    from src.tool_security import PLAN_MODE_READONLY_TOOLS

    if tool in PLAN_MODE_READONLY_TOOLS:
        return "reads"
    if tool.startswith("manage_"):
        try:
            action = str(json.loads(arguments).get("action") or "").strip().lower()
        except (ValueError, AttributeError, TypeError):
            action = ""
        if action in _READ_ACTIONS:
            return "reads"
    return "changes"


# ── Writing ──────────────────────────────────────────────────────────────────

class _Recorder:
    """Writes one turn. Every method swallows database errors after logging one."""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.seq = 0
        self.open_action: Optional[str] = None
        self.text = ""
        self.waiting = False
        self.failed = False
        self.marks: set = set()
        self._broken = False

    def _write(self, work) -> None:
        if self._broken:
            return
        try:
            from core.database import SessionLocal
            db = SessionLocal()
            try:
                work(db)
                db.commit()
            finally:
                db.close()
        except Exception as exc:
            self._broken = True
            logger.warning("Action log stopped for run %s: %s", self.run_id, exc)

    def add_action(self, tool: str, arguments: str, status: str, *, output: str = "",
                   exit_code: Optional[int] = None, request_id: Optional[str] = None) -> str:
        from core.database import AgentAction, AgentRun, utcnow_naive
        self.seq += 1
        secret = tool in _SECRET_TOOLS
        action = AgentAction(
            id=str(uuid.uuid4()), run_id=self.run_id, seq=self.seq, tool=tool,
            effect=effect_of(tool, arguments),
            arguments=_HIDDEN if secret else _short(arguments, _MAX_ARGUMENTS),
            output=_HIDDEN if secret and output else _short(output, _MAX_OUTPUT),
            exit_code=exit_code, status=status, request_id=request_id,
            started_at=utcnow_naive(),
            ended_at=None if status in ("started", "waiting") else utcnow_naive(),
        )
        action_id = action.id
        partial = _short(self.text[-_MAX_PARTIAL:], _MAX_PARTIAL)
        marks = ",".join(sorted(self.marks))

        def work(db):
            db.add(action)
            db.query(AgentRun).filter(AgentRun.id == self.run_id).update({"partial": partial, "marks": marks})
        self._write(work)
        return action_id

    def end_action(self, data: Dict[str, Any]) -> None:
        tool = str(data.get("tool") or "")
        code = data.get("exit_code")
        code = code if isinstance(code, int) else None
        output = str(data.get("output") or "")
        if self.open_action is None:
            # No tool_start came first, so the policy refused the call.
            self.add_action(tool, str(data.get("command") or ""), "blocked", output=output, exit_code=code)
            return
        action_id, self.open_action = self.open_action, None
        status = "failed" if data.get("failed") or code not in (0, None) else "ok"
        self._write(lambda db: _end(db, action_id, status, tool, output, code))

    def observe(self, chunk: Any) -> None:
        if not isinstance(chunk, str):
            return
        if chunk.startswith("event: error"):
            self.failed = True
            return
        if not chunk.startswith("data: ") or chunk.startswith("data: [DONE]"):
            return
        try:
            data = json.loads(chunk[6:])
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        kind = data.get("type")
        if isinstance(data.get("delta"), str) and not data.get("thinking"):
            self.text += data["delta"]
        elif kind == "injection_warning":
            self.mark_flagged()
        elif kind == "tool_start":
            if is_outside_source(data.get("tool"), data.get("command")):
                self.marks.add("outside")
            self.open_action = self.add_action(
                str(data.get("tool") or ""), str(data.get("command") or ""), "started")
        elif kind == "tool_output":
            self.end_action(data)
        elif kind == "tool_approval_request":
            self.waiting = True
            self.add_action(str(data.get("tool") or ""), str(data.get("preview") or ""),
                            "waiting", request_id=data.get("request_id"))
        elif kind == "ask_user":
            self.waiting = True

    def mark_flagged(self) -> None:
        from core.database import AgentRun
        self.marks |= {"outside", "flagged"}
        marks = ",".join(sorted(self.marks))
        self._write(lambda db: db.query(AgentRun).filter(AgentRun.id == self.run_id).update({"marks": marks}))

    def finish(self, status: str) -> None:
        from core.database import AgentRun, utcnow_naive
        partial = _short(self.text[-_MAX_PARTIAL:], _MAX_PARTIAL)

        def work(db):
            if self.open_action:
                # Cancelled while the tool ran, so it may have taken effect.
                _end(db, self.open_action, "unknown")
            db.query(AgentRun).filter(AgentRun.id == self.run_id).update(
                {"status": status, "partial": partial, "ended_at": utcnow_naive()})
        self._write(work)


def _end(db, action_id: str, status: str, tool: str = "", output: str = "",
         exit_code: Optional[int] = None) -> None:
    from core.database import AgentAction, utcnow_naive
    db.query(AgentAction).filter(AgentAction.id == action_id).update({
        "status": status,
        "output": _HIDDEN if tool in _SECRET_TOOLS and output else _short(output, _MAX_OUTPUT),
        "exit_code": exit_code,
        "ended_at": utcnow_naive(),
    })


def _open(source: str, owner: Optional[str], session_id: Optional[str],
          agent_id: Optional[str], request: str, model: Optional[str]) -> Optional[_Recorder]:
    try:
        from core.database import AgentRun, SessionLocal
        run_id = str(uuid.uuid4())
        db = SessionLocal()
        try:
            db.add(AgentRun(
                id=run_id, owner=owner or "", source=source, session_id=session_id,
                agent_id=agent_id or None, model=model, request=_short(request, _MAX_REQUEST),
                status="running", boot_id=BOOT_ID,
            ))
            db.commit()
        finally:
            db.close()
        return _Recorder(run_id)
    except Exception as exc:
        logger.warning("Action log unavailable, this turn is not recorded: %s", exc)
        return None


async def record(
    stream: AsyncGenerator[str, None],
    *,
    source: str,
    owner: Optional[str],
    session_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    request: str = "",
    model: Optional[str] = None,
    enabled: bool = True,
) -> AsyncGenerator[str, None]:
    """Pass `stream` through unchanged while writing its tool calls down.

    The agent loop yields `tool_start` and only runs the tool once it is asked
    for the next event, so observing each event before passing it on puts the
    action in the database before it can have any effect.
    """
    rec = _open(source, owner, session_id, agent_id, request, model) if enabled else None
    status = "error"
    try:
        async for chunk in stream:
            if rec:
                rec.observe(chunk)
            yield chunk
        status = "done"
    except (asyncio.CancelledError, GeneratorExit):
        status = "interrupted" if _shutting_down else "stopped"
        raise
    finally:
        try:
            if hasattr(stream, "aclose"):
                await stream.aclose()
        finally:
            if rec:
                if status == "done":
                    status = "error" if rec.failed else "waiting" if rec.waiting else "done"
                rec.finish(status)


def settle_approval(request_id: str, status: str, output: Any = "",
                    exit_code: Optional[int] = None) -> None:
    """Record what became of an action that waited for a person."""
    try:
        from core.database import AgentAction, AgentRun, SessionLocal
        db = SessionLocal()
        try:
            row = db.query(AgentAction).filter(AgentAction.request_id == request_id).first()
            if row is not None:
                _end(db, row.id, status, row.tool, str(output or ""), exit_code)
                db.flush()
                left = db.query(AgentAction.id).filter(
                    AgentAction.run_id == row.run_id, AgentAction.status == "waiting").first()
                if left is None:
                    # Nothing is left to decide, so the turn no longer waits.
                    db.query(AgentRun).filter(
                        AgentRun.id == row.run_id, AgentRun.status == "waiting",
                    ).update({"status": "done"}, synchronize_session=False)
                db.commit()
        finally:
            db.close()
    except Exception as exc:
        logger.warning("Action log could not record approval %s: %s", request_id, exc)


# ── After a restart ──────────────────────────────────────────────────────────

def recover_interrupted() -> int:
    """Mark turns that an earlier process left running. Returns how many.

    Call once at startup. It only relabels rows: no tool runs and no model is
    called. Also drops log entries older than KEEP_DAYS.
    """
    try:
        from core.database import AgentAction, AgentRun, SessionLocal, utcnow_naive
        db = SessionLocal()
        try:
            left = [r.id for r in db.query(AgentRun.id).filter(
                AgentRun.status == "running", AgentRun.boot_id != BOOT_ID)]
            if left:
                db.query(AgentAction).filter(
                    AgentAction.run_id.in_(left), AgentAction.status == "started",
                ).update({"status": "unknown"}, synchronize_session=False)
                db.query(AgentRun).filter(AgentRun.id.in_(left)).update(
                    {"status": "interrupted", "ended_at": utcnow_naive()}, synchronize_session=False)
            cutoff = utcnow_naive() - timedelta(days=KEEP_DAYS)
            old = [r.id for r in db.query(AgentRun.id).filter(AgentRun.started_at < cutoff)]
            _delete_runs(db, old)
            db.commit()
        finally:
            db.close()
        if left:
            logger.info("%d agent turn(s) were cut off by the last restart", len(left))
        return len(left)
    except Exception as exc:
        logger.warning("Could not check for interrupted agent turns: %s", exc)
        return 0


def _delete_runs(db, run_ids: List[str]) -> int:
    from core.database import AgentAction, AgentRun
    for i in range(0, len(run_ids), 400):
        part = run_ids[i:i + 400]
        db.query(AgentAction).filter(AgentAction.run_id.in_(part)).delete(synchronize_session=False)
        db.query(AgentRun).filter(AgentRun.id.in_(part)).delete(synchronize_session=False)
    return len(run_ids)


def forget_session(session_id: str) -> None:
    """Drop the log of a conversation the user deleted."""
    try:
        from core.database import AgentRun, SessionLocal
        db = SessionLocal()
        try:
            _delete_runs(db, [r.id for r in db.query(AgentRun.id).filter(AgentRun.session_id == session_id)])
            db.commit()
        finally:
            db.close()
    except Exception as exc:
        logger.warning("Could not delete the action log of %s: %s", session_id, exc)


def restore_marks(run) -> None:
    """Keep the stricter approval rules when a turn that had read outside text
    is carried on. Those marks are otherwise saved with the reply, and an
    interrupted turn has none, yet its last words may echo what it read."""
    if run.marks:
        mark_session(run.session_id, flagged="flagged" in run.marks)


def resume_message(run, actions) -> str:
    """The message that continues an interrupted turn.

    It names tools and their arguments, never their output: that can hold text
    from web pages and emails, which must not arrive as the user's own words.
    """
    def line(a) -> str:
        args = re.sub(r"\s+", " ", a.arguments or "")[:160]
        return f"- {a.tool}: {args}" if args else f"- {a.tool}"

    parts = ["Cerberus restarted while you were working on my last request. Pick it up from where it stopped."]
    done = [a for a in actions if a.status == "ok" and a.effect == "changes"]
    unsure = [a for a in actions if a.status == "unknown" and a.effect == "changes"]
    if done:
        parts.append("Finished before the restart, so do not do these again:\n" + "\n".join(map(line, done[-20:])))
    if unsure:
        parts.append("Started but never reported back, so check whether each one took effect "
                     "before you repeat it, and ask me if you can't tell:\n" + "\n".join(map(line, unsure)))
    if not done and not unsure:
        parts.append("Nothing had been changed yet.")
    parts.append("Look things up again if you need them: what you had read is gone.")
    if run.partial:
        parts.append("Your reply so far ended with:\n" + run.partial[-500:])
    return "\n\n".join(parts)
