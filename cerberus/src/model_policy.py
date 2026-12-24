"""Per-user model limits (allowed_models / block_all_models).

One set of rules for every place where a user picks a model: chat, compare,
research, scheduled tasks, agents and the model tools.
"""

from __future__ import annotations

from typing import Optional

from fastapi import HTTPException


def _norm(model: Optional[str]) -> str:
    return str(model or "").strip().casefold()


def allowed_models_from_privileges(privs: Optional[dict]) -> Optional[frozenset]:
    """Allowed model ids (normalized), an empty set for "none", None for "any"."""
    if not isinstance(privs, dict):
        return None
    if privs.get("block_all_models"):
        return frozenset()
    raw = privs.get("allowed_models")
    allowed = frozenset(_norm(m) for m in raw if isinstance(m, str) and m.strip()) if isinstance(raw, list) else frozenset()
    return allowed if privs.get("allowed_models_restricted") or allowed else None


def allowed_models_for_owner(owner: Optional[str], auth_manager=None) -> Optional[frozenset]:
    """The limits of ``owner``. None (no limit) for admins, in single-user mode
    and for owners that are not accounts."""
    from src.auth_helpers import _auth_disabled

    owner = str(owner or "").strip().lower()
    if not owner or _auth_disabled():
        return None
    if auth_manager is None:
        from core.auth import AuthManager
        auth_manager = AuthManager()
    users = getattr(auth_manager, "users", None)
    if isinstance(users, dict) and owner not in users:
        return None
    return allowed_models_from_privileges(auth_manager.get_privileges(owner))


def is_model_allowed(model: Optional[str], allowed: Optional[frozenset]) -> bool:
    return allowed is None or _norm(model) in allowed


def model_denial(owner: Optional[str], model: Optional[str], auth_manager=None) -> Optional[str]:
    """Why ``owner`` may not use ``model``, or None when they may."""
    if is_model_allowed(model, allowed_models_for_owner(owner, auth_manager)):
        return None
    return f"Your account is not allowed to use model '{model or ''}'."


def require_model_allowed(owner: Optional[str], model: Optional[str], auth_manager=None) -> None:
    denial = model_denial(owner, model, auth_manager)
    if denial:
        raise HTTPException(403, denial)
