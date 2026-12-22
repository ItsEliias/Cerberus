"""Opening Home must never erase data.

Home used to POST to /api/cerberus/ce/wipe-personal-data the first time it
opened in a browser. The server then deleted every calendar event and cleared
goals and finance. Deliberate wipes live in the admin Danger Zone only.
"""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import core.database as database
import routes.cerberus_os_routes as os_routes
import src.cerberus_config as config

OLD_URL = "/api/cerberus/ce/wipe-personal-data"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(os_routes, "get_current_user", lambda request: "sample")
    app = FastAPI()
    app.include_router(os_routes.setup_cerberus_routes())
    return TestClient(app)


def test_request_from_an_old_cached_page_erases_nothing(client, monkeypatch, tmp_path):
    from datetime import datetime

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    database.Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", session)
    monkeypatch.setattr(config, "_DATA_DIR", tmp_path)
    db = session()
    db.add(database.CalendarCal(id="cal", name="Sample"))
    db.add(
        database.CalendarEvent(
            uid="event", calendar_id="cal", summary="Sample",
            dtstart=datetime(2030, 1, 1, 9), dtend=datetime(2030, 1, 1, 10),
        )
    )
    db.commit()
    db.close()
    kept = {
        "goals.json": {"goals": [{"id": "g", "title": "Sample goal"}]},
        "personal_finance.json": {"bills": [{"name": "Sample bill", "amount": 1}]},
    }
    for name, data in kept.items():
        (tmp_path / name).write_text(json.dumps(data), encoding="utf-8")

    assert client.post(OLD_URL).status_code in (404, 405)

    db = session()
    assert db.query(database.CalendarEvent).count() == 1
    db.close()
    for name, data in kept.items():
        assert json.loads((tmp_path / name).read_text(encoding="utf-8")) == data


def test_no_cerberus_route_offers_a_wipe():
    paths = [r.path for r in os_routes.setup_cerberus_routes().routes]
    assert paths
    assert not [p for p in paths if "wipe" in p]
