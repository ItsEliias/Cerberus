"""Who may read a generated image by filename."""
import json

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

import core.database as cdb
from src import generated_images as gi

NAME = "a" * 12 + ".png"


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'img.db'}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    cdb.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(cdb, "SessionLocal", factory)
    session = factory()
    for owner in ("alice", "bob"):
        session.add(cdb.Session(id=f"s-{owner}", name="chat", owner=owner, endpoint_url="", model=""))
    session.commit()
    yield session
    session.close()


def _shown_in(db, owner):
    db.add(cdb.ChatMessage(
        id=f"m-{owner}", session_id=f"s-{owner}", role="assistant", content="",
        meta_data=json.dumps({"tool_events": [{"image_url": f"/api/generated-image/{NAME}"}]}),
    ))
    db.commit()


def _status(user, name=NAME):
    try:
        gi.check_generated_image_access(name, user)
    except HTTPException as exc:
        return exc.status_code
    return 200


def test_row_owner_decides(db):
    db.add(cdb.GalleryImage(id="i", filename=NAME, owner="alice"))
    db.commit()
    assert _status("alice") == 200
    assert _status("bob") == 404
    assert _status("internal-tool") == 200


def test_no_identity_is_refused(db):
    assert _status(None) == 401
    assert _status("") == 401


def test_failed_lookup_is_refused(db, monkeypatch):
    def broken():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(cdb, "SessionLocal", broken)
    assert _status("alice") == 503


def test_image_without_owner_follows_the_chat_that_shows_it(db):
    db.add(cdb.GalleryImage(id="i", filename=NAME, owner=None))
    _shown_in(db, "alice")
    assert _status("alice") == 200
    assert _status("bob") == 404


def test_image_without_row_follows_the_chat_that_shows_it(db):
    _shown_in(db, "alice")
    assert _status("alice") == 200
    assert _status("bob") == 404


def test_image_without_owner_follows_its_session(db):
    db.add(cdb.GalleryImage(id="i", filename=NAME, owner=None, session_id="s-alice"))
    db.commit()
    assert _status("alice") == 200
    assert _status("bob") == 404


def test_image_nothing_ties_to_anyone_still_opens(db):
    assert _status("alice") == 200


@pytest.mark.parametrize("name", ["../../secret.png", "%", None])
def test_bad_name_is_a_400_before_any_lookup(db, name):
    assert _status("alice", name) == 400
