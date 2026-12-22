"""When a scheduled task may try again by itself, and how long it waits.

A task is only repeated when the model could not be reached and no tool had run
or was waiting for approval.
Then the first attempt did nothing, so a second one can't send an email twice.
Any other failure is reported once and left to the user.

The rule and the 5, 15 and 30 minute waits come from hermes-agent
cron/unreachable_retry.py at fc64a5df (MIT).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Optional

RETRY_DELAYS_S = (300, 900, 1800)

# Rate limited, bad gateway, unavailable, timed out, overloaded. llm_core also
# uses 502 to 504 for a refused connection, a DNS failure and a read timeout.
_UNREACHABLE = frozenset({429, 502, 503, 504, 529})


class TaskModelError(RuntimeError):
    """The model failed during a task. `partial` is what it had written so far."""

    def __init__(self, message: str, *, status: int = 0, tools_ran: bool = False, partial: str = ""):
        super().__init__(message)
        self.status = status
        self.tools_ran = tools_ran
        self.partial = partial

    @property
    def can_retry(self) -> bool:
        return self.status in _UNREACHABLE and not self.tools_ran


def parse_error_event(event: str) -> Optional[tuple]:
    """(status, message) of an `event: error` chunk, or None for anything else."""
    if not event.startswith("event: error"):
        return None
    data = {}
    for line in event.splitlines():
        if line.startswith("data:"):
            try:
                data = json.loads(line[5:])
            except ValueError:
                pass
            break
    if not isinstance(data, dict):
        data = {}
    message = data.get("error") or data.get("text") or "The model returned an error"
    status = data.get("status")
    return (status if isinstance(status, int) else 0), str(message)[:500]


def next_attempt(attempts: int, now: datetime, regular: Optional[datetime]) -> Optional[datetime]:
    """When to try again after `attempts` retries, or None to give up.

    None too when the task's own schedule comes round first: that run is the
    next attempt, and moving it would only make the task drift.
    """
    if attempts >= len(RETRY_DELAYS_S):
        return None
    when = now + timedelta(seconds=RETRY_DELAYS_S[attempts])
    return None if regular is not None and regular <= when else when
