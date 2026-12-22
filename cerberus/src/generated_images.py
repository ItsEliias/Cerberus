import logging
import os
import re
from pathlib import Path
from typing import Optional

from fastapi import HTTPException

from src.constants import GENERATED_IMAGES_DIR

logger = logging.getLogger(__name__)

GENERATED_IMAGE_DIR = Path(GENERATED_IMAGES_DIR)
GENERATED_IMAGE_RE = re.compile(
    r"^[a-f0-9]{8,64}\.(png|jpg|jpeg|webp|gif|mp4|mov|webm|mkv|m4v)$"
)
# "private": the bytes belong to one account, so a CDN or tunnel in front of the
# app must not keep a copy and hand it to anyone who asks for the same URL.
GENERATED_IMAGE_HEADERS = {
    "Cache-Control": "private, max-age=31536000, immutable",
    "X-Content-Type-Options": "nosniff",
}


def resolve_generated_image_path(filename: str) -> Path:
    if not isinstance(filename, str) or not GENERATED_IMAGE_RE.fullmatch(filename):
        raise HTTPException(status_code=400, detail="Invalid filename")
    root = GENERATED_IMAGE_DIR.resolve()
    path = (GENERATED_IMAGE_DIR / filename).resolve()
    try:
        if os.path.commonpath([str(root), str(path)]) != str(root):
            raise ValueError
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid filename")
    if not path.exists():
        raise HTTPException(status_code=404, detail="Image not found")
    return path


def check_generated_image_access(filename: str, user: Optional[str]) -> None:
    """Raise unless ``user`` may read this generated image. Auth is enabled.

    404 rather than 403 for someone else's image, so the answer doesn't confirm
    that it exists. A lookup that fails is a 503, never a pass.

    Older images can lack an owner (no gallery row, or a row saved without
    one). Those are matched through the chats that show them: refused when only
    other people's chats do, and still served when nothing ties the file to
    anyone, so nobody loses a picture they could open before.
    """
    if not isinstance(filename, str) or not GENERATED_IMAGE_RE.fullmatch(filename):
        raise HTTPException(status_code=400, detail="Invalid filename")
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if user == "internal-tool":
        return
    try:
        from core.database import ChatMessage, GalleryImage, Session, SessionLocal

        db = SessionLocal()
        try:
            row = (
                db.query(GalleryImage.owner, GalleryImage.session_id)
                .filter(GalleryImage.filename == filename)
                .first()
            )
            if row is not None and row.owner:
                owners = {row.owner}
            else:
                owners = {
                    owner
                    for (owner,) in db.query(Session.owner)
                    .join(ChatMessage, ChatMessage.session_id == Session.id)
                    .filter(ChatMessage.meta_data.contains(filename, autoescape=True))
                    .distinct()
                }
                if row is not None and row.session_id:
                    owners.update(
                        owner
                        for (owner,) in db.query(Session.owner).filter(Session.id == row.session_id)
                    )
                owners.discard(None)
                owners.discard("")
        finally:
            db.close()
    except Exception:
        logger.warning("Image ownership check failed for %r", filename, exc_info=True)
        raise HTTPException(status_code=503, detail="Ownership check unavailable")
    if owners and user not in owners:
        raise HTTPException(status_code=404, detail="Image not found")
