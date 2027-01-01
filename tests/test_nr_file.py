"""설치계획서 첨부파일 — 확장이 보내고, 로그인한 사람이 내려받는다."""

import sqlite3
from pathlib import Path

import pytest

from nara import nr_file
from nara.config import load_settings
from nara.db import attachments_dir, connect, migrate
from nara.web.app import create_app

SETTINGS = load_settings(Path(__file__).resolve().parents[1] / "config.toml")
TOKEN = "test-import-token"
NOW = "2027-01-01T09:00:00"
URL = "/api/nr-plans/file"
PDF = b"%PDF-1.7 drawing"


@pytest.fixture
def path(tmp_path):
    db = tmp_path / "w.db"
    conn = connect(db)
    migrate(conn)
    conn.execute(
        "INSERT INTO nr_plan (id, key, org_name, building_name, received_at, updated_at) "
        "VALUES (7, '2026-001', '기관', '건물', ?, ?)",
        (NOW, NOW),
    )
    conn.commit()
    conn.close()
    return db


@pytest.fixture
def client(path):
    app = create_app(path, secret_key="test-secret", import_token=TOKEN, settings=SETTINGS)
    app.testing = True
    return app.test_client()


def _send(client, data=PDF, token=TOKEN, **args):
    query = {"key": "2026-001", "kind": "drawing", "name": "지열 도면.pdf", **args}
    return client.post(
        URL, query_string=query, data=data, headers={"Authorization": f"Bearer {token}"}
    )


def _rows(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT kind, filename, path, size FROM nr_plan_file").fetchall()
    finally:
        conn.close()


def _stored(path):
    return [p for p in (attachments_dir(path) / "nr").rglob("*") if p.is_file()]


def _log_in(client, path):
    conn = connect(path)
    cursor = conn.execute(
        "INSERT INTO app_user (email, name, password_hash, must_change, created_at) "
        "VALUES ('a@b.c', '가', 'x', 0, ?)",
        (NOW,),
    )
    conn.commit()
    conn.close()
    with client.session_transaction() as session:
        session["uid"] = cursor.lastrowid


def test_a_file_is_stored_and_can_be_downloaded(client, path):
    resp = _send(client)
    assert (resp.status_code, resp.get_json()["saved"]) == (200, "created")
    _log_in(client, path)
    page = client.get("/nr/7").get_data(as_text=True)
    assert "설치 도면" in page and "지열 도면.pdf" in page
    got = client.get(f"/nr/file/{resp.get_json()['id']}")
    assert got.data == PDF
    assert got.headers["Content-Disposition"].startswith("attachment")


def test_a_file_over_the_json_limit_is_accepted(client, path):
    big = b"x" * (3 * 1024 * 1024)
    assert _send(client, big).status_code == 200
    assert _rows(path)[0][3] == len(big)


def test_the_same_content_twice_is_kept_once(client, path):
    _send(client)
    assert _send(client).get_json()["saved"] == "unchanged"
    assert len(_rows(path)) == len(_stored(path)) == 1


def test_a_lost_file_is_restored_when_sent_again(client, path):
    _send(client)
    _stored(path)[0].unlink()
    assert _send(client).get_json()["saved"] == "created"
    assert len(_rows(path)) == len(_stored(path)) == 1


def test_a_hostile_name_stays_inside_the_folder(client, path):
    assert _send(client, name="../../../etc/x.pdf").status_code == 200
    assert _rows(path)[0][1] == "x.pdf"
    assert len(_stored(path)) == 1


@pytest.mark.parametrize(
    ("args", "status"),
    [
        ({"key": "none"}, 404),
        ({"kind": "nope"}, 400),
        ({"data": b""}, 400),
        ({"token": "no"}, 401),
    ],
)
def test_bad_requests_leave_nothing_behind(client, path, args, status):
    assert _send(client, **args).status_code == status
    assert _rows(path) == []
    assert not (attachments_dir(path) / "nr").exists() or _stored(path) == []


def test_an_oversized_file_is_refused_and_removed(client, path, monkeypatch):
    monkeypatch.setattr(nr_file, "MAX_FILE_BYTES", 4)
    assert _send(client).status_code == 400
    assert _rows(path) == [] and _stored(path) == []


def test_downloading_needs_a_login(client):
    file_id = _send(client).get_json()["id"]
    assert client.get(f"/nr/file/{file_id}").status_code == 302


def test_known_returns_only_plans_we_have(client):
    auth = {"Authorization": f"Bearer {TOKEN}"}
    url = "/api/nr-plans/known"
    got = client.post(url, json={"keys": ["2026-001", "none"]}, headers=auth)
    assert got.get_json() == {"ok": True, "keys": ["2026-001"]}
    assert client.post(url, json={"keys": []}, headers=auth).get_json()["keys"] == []
    assert client.post(url, json={"keys": [1]}, headers=auth).status_code == 400
    assert client.post(url, json={"keys": []}).status_code == 401
