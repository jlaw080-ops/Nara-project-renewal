"""웹 조회 화면 — DB가 필요한 테스트."""

import html
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from flask import Flask
from openpyxl import load_workbook
from typer.testing import CliRunner
from werkzeug.security import generate_password_hash

from nara.auth import BAD_LOGIN, LOCKED, add_user
from nara.cli import app as cli_app
from nara.config import load_settings
from nara.db import connect, migrate
from nara.energy import kind_for
from nara.nr_apply import ingest as nr_ingest
from nara.store import ensure_project, upsert_org
from nara.verdict import BEFORE, BUILDING, DONE, UNKNOWN
from nara.web import edit
from nara.web.app import create_app, get_conn
from nara.web.data import (
    DatabaseMissing,
    last_runs,
    list_projects,
    open_readonly,
    org_options,
    project_detail,
    safe_url,
)
from nara.web.query import NO_VERDICT, Filters


def _make_db(path: Path) -> Path:
    conn = connect(path)
    migrate(conn)
    conn.close()
    return path


SETTINGS = load_settings(Path(__file__).resolve().parents[1] / "config.toml")
NOW = "2026-09-27T09:00:00"
RUNS_NOW = datetime(2026, 9, 27, 9, 0, 0)


def _org(conn, name, tier):
    org_id = upsert_org(conn, name, SETTINGS, NOW)
    # 설정 파일의 관심기관 목록과 무관하게 테스트가 tier를 정한다.
    conn.execute("UPDATE org SET tier = ? WHERE id = ?", (tier, org_id))
    return org_id


def _project(conn, org_id, name, source="g2b"):
    return ensure_project(conn, org_id, name, source, NOW)


def _notice(conn, project_id, org_id, bid_no, title, notice_date):
    conn.execute(
        "INSERT INTO notice (bid_no, project_id, org_id, org_name, title, notice_date, "
        "open_date, collected_at) VALUES (?, ?, ?, (SELECT name FROM org WHERE id = ?), "
        "?, ?, ?, ?)",
        (bid_no, project_id, org_id, org_id, title, notice_date, notice_date, NOW),
    )


def _award(conn, bid_no, winner, award_date):
    conn.execute(
        "INSERT INTO award (bid_no, winner, award_date, checked_at) VALUES (?, ?, ?, ?)",
        (bid_no, winner, award_date, NOW),
    )


def _verdict(
    conn,
    project_id,
    verdict,
    when="2026-09-20T09:00:00",
    decided_by="rule",
    reason="",
    evidence_json=None,
):
    conn.execute(
        "INSERT INTO status_check (project_id, verdict, reason, decided_by, evidence_json, "
        "checked_at) VALUES (?, ?, ?, ?, ?, ?)",
        (project_id, verdict, reason, decided_by, evidence_json, when),
    )


def _dept(conn, project_id, dept, when, decided_by="imported", confirmed=1, note=None):
    conn.execute(
        "INSERT INTO dept_check (project_id, exec_dept, decided_by, confirmed, note, "
        "checked_at) VALUES (?, ?, ?, ?, ?, ?)",
        (project_id, dept, decided_by, confirmed, note, when),
    )


@pytest.fixture
def world(tmp_path):
    """실제 모양을 줄인 DB. 공고 있는 사업·재공고·시트 이관(공고 없음)·판정 전을 다 담는다."""
    path = tmp_path / "w.db"
    conn = connect(path)
    migrate(conn)
    wanju = _org(conn, "전북특별자치도 완주군", "focus")
    seongnam = _org(conn, "경기도 성남시", "rest")
    ids = {}

    ids["gym"] = _project(conn, wanju, "완주군 다목적체육관")
    _notice(conn, ids["gym"], wanju, "N1", "완주군 다목적체육관 건립 설계용역", "2026-03-10")
    _verdict(conn, ids["gym"], BEFORE)

    ids["welfare"] = _project(conn, wanju, "완주군 종합사회복지관")
    _notice(conn, ids["welfare"], wanju, "N2A", "완주군 종합사회복지관 설계용역", "2026-01-05")
    _notice(
        conn, ids["welfare"], wanju, "N2B", "완주군 종합사회복지관 설계용역(재공고)", "2026-02-20"
    )
    _award(conn, "N2B", "가건축", "2026-03-01")
    _verdict(conn, ids["welfare"], BUILDING)

    ids["museum"] = _project(conn, seongnam, "성남시 박물관")
    _notice(
        conn,
        ids["museum"],
        seongnam,
        "N3",
        "성남시 박물관 건립공사 설계의도구현 용역",
        "2025-11-01",
    )
    _verdict(conn, ids["museum"], DONE)

    ids["sheet_unknown"] = _project(conn, wanju, "완주 풍류체험관", source="manual")
    _verdict(conn, ids["sheet_unknown"], UNKNOWN, decided_by="imported")

    ids["sheet_new"] = _project(conn, seongnam, "여수동 100% 친환경 센터", source="manual")

    ids["culture"] = _project(conn, seongnam, "성남시 문화복합시설")
    _notice(conn, ids["culture"], seongnam, "N6", "성남시 체육관 리모델링", "2026-04-01")

    conn.commit()
    conn.close()
    return path, ids


def _list(path, **kw):
    with closing(open_readonly(path)) as conn:
        return list_projects(conn, Filters(**kw))


def _names(result):
    return [row["name"] for row in result.rows]


def _detail(path, project_id):
    with closing(open_readonly(path)) as conn:
        return project_detail(conn, project_id)


def test_open_readonly_refuses_writes(tmp_path):
    """1단계는 읽기 전용이다. 화면에 버그가 있어도 자료를 바꿀 수 없어야 한다."""
    with closing(open_readonly(_make_db(tmp_path / "t.db"))) as conn:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("INSERT INTO app_state (key, value) VALUES ('x', 'y')")


def test_open_readonly_does_not_create_a_missing_file(tmp_path):
    """오타 난 경로에 빈 DB를 만들면 '자료 0건'이 정상으로 보인다."""
    missing = tmp_path / "nope.db"
    with pytest.raises(DatabaseMissing):
        open_readonly(missing)
    assert not missing.exists()


def test_open_readonly_opens_a_path_with_space_and_hash(tmp_path):
    """실측: '#'을 URI에 그대로 넣으면 SQLite가 그 뒤를 잘라 엉뚱한 빈 DB를 연다.

    오류가 아니라 'no such table'만 난다. 업무 파일은 공백이 든 폴더
    ('ENERGINNO Dropbox')에 있다.
    """
    folder = tmp_path / "sp ace #dir"
    folder.mkdir()
    with closing(open_readonly(_make_db(folder / "n a#ra.db"))) as conn:
        assert conn.execute("SELECT value FROM app_state").fetchone()[0] == "1"


def test_open_readonly_returns_rows_by_column_name(tmp_path):
    with closing(open_readonly(_make_db(tmp_path / "t.db"))) as conn:
        row = conn.execute("SELECT key FROM app_state").fetchone()
    assert row["key"] == "schema_version"


def test_list_puts_the_newest_notice_first_and_sheet_projects_last(world):
    """기본은 공고일 내림차순. 공고 없는 사업은 방향과 관계없이 맨 뒤, 그 안에서는 id순."""
    result = _list(world[0])
    assert _names(result) == [
        "성남시 문화복합시설",
        "완주군 다목적체육관",
        "완주군 종합사회복지관",
        "성남시 박물관",
        "완주 풍류체험관",
        "여수동 100% 친환경 센터",
    ]
    assert (result.total, result.matched, result.excluded_no_notice) == (6, 6, None)
    assert result.truncated is False


def test_list_shows_a_renoticed_project_once_with_its_latest_notice(world):
    """유찰 재공고가 있어도 목록엔 한 줄. 붙는 공고·낙찰업체는 최신 공고의 것이다."""
    path, ids = world
    rows = [r for r in _list(path).rows if r["id"] == ids["welfare"]]
    assert len(rows) == 1
    assert rows[0]["notice_date"] == "2026-02-20"
    assert rows[0]["notice_title"] == "완주군 종합사회복지관 설계용역(재공고)"
    assert rows[0]["winner"] == "가건축"


def test_date_filter_drops_projects_without_a_notice_and_counts_them(world):
    """시트에서 이관한 사업은 공고일이 없어 기간 조건에서 빠진다. 빠진 수를 알려야 한다."""
    result = _list(world[0], date_from="2026-01-01")
    assert _names(result) == ["성남시 문화복합시설", "완주군 다목적체육관", "완주군 종합사회복지관"]
    assert result.excluded_no_notice == 2


def test_excluded_count_follows_the_other_conditions(world):
    """고정값이 아니다. 다른 조건에 걸리는 공고 없는 사업만 센다."""
    path, _ = world
    with closing(open_readonly(path)) as conn:
        seongnam = conn.execute("SELECT id FROM org WHERE name = '경기도 성남시'").fetchone()[0]
    result = _list(path, date_from="2026-01-01", orgs=(seongnam,))
    assert _names(result) == ["성남시 문화복합시설"]
    assert result.excluded_no_notice == 1


def test_date_filter_uses_the_notice_that_is_shown(world):
    """보이는 공고와 거른 공고가 다르면 '1월 조건인데 왜 2월 공고가 보이지'가 된다.

    종합사회복지관의 옛 공고(1월 5일)는 기간 안이지만 보이는 공고는 2월 20일이다.
    """
    assert _names(_list(world[0], date_to="2026-01-31")) == ["성남시 박물관"]


def test_search_finds_project_name_and_notice_title(world):
    """공고명으로만 걸린 행은 그 공고명을 함께 돌려준다 — 목록엔 사업명만 보인다."""
    path, ids = world
    rows = {r["id"]: r for r in _list(path, q="체육").rows}
    assert set(rows) == {ids["gym"], ids["culture"]}
    assert rows[ids["gym"]]["matched_title"] is None
    assert rows[ids["culture"]]["matched_title"] == "성남시 체육관 리모델링"


def test_search_finds_a_sheet_project_by_its_name(world):
    """공고명만 찾으면 시트에서 이관한 95건은 이름으로 영영 못 찾는다."""
    assert _names(_list(world[0], q="풍류")) == ["완주 풍류체험관"]


def test_search_takes_percent_literally(world):
    assert _names(_list(world[0], q="100%")) == ["여수동 100% 친환경 센터"]
    assert _names(_list(world[0], q="%")) == ["여수동 100% 친환경 센터"]


def test_verdict_filter_includes_projects_not_yet_judged(world):
    path, _ = world
    assert _names(_list(path, verdicts=(BEFORE,))) == ["완주군 다목적체육관"]
    assert _names(_list(path, verdicts=(NO_VERDICT,))) == [
        "성남시 문화복합시설",
        "여수동 100% 친환경 센터",
    ]
    assert _names(_list(path, verdicts=(BUILDING, NO_VERDICT))) == [
        "성남시 문화복합시설",
        "완주군 종합사회복지관",
        "여수동 100% 친환경 센터",
    ]


def test_verdict_sort_follows_the_stages_and_keeps_unjudged_last(world):
    """가나다순이면 '미확인·시공 중·준공 완료·착공 전'이 된다.

    '판정 전'을 단계에 넣으면 내림차순에서 맨 앞으로 올라와 판정된 사업을 가린다.
    """
    path, _ = world
    assert _names(_list(path, sort="verdict", desc=False)) == [
        "완주군 다목적체육관",
        "완주군 종합사회복지관",
        "성남시 박물관",
        "완주 풍류체험관",
        "여수동 100% 친환경 센터",
        "성남시 문화복합시설",
    ]
    assert _names(_list(path, sort="verdict", desc=True)) == [
        "완주 풍류체험관",
        "성남시 박물관",
        "완주군 종합사회복지관",
        "완주군 다목적체육관",
        "여수동 100% 친환경 센터",
        "성남시 문화복합시설",
    ]


def test_focus_only_keeps_focus_orgs(world):
    assert _names(_list(world[0], focus_only=True)) == [
        "완주군 다목적체육관",
        "완주군 종합사회복지관",
        "완주 풍류체험관",
    ]


def test_kind_filter_keeps_only_orgs_of_the_chosen_kinds(world):
    """기관 성격으로 거른다. 둘을 고르면 둘 중 하나에 속한 기관의 사업이 모두 나온다."""
    path, _ = world
    conn = connect(path)
    conn.execute("UPDATE org SET kind = 'education' WHERE name = '경기도 성남시'")
    conn.commit()
    conn.close()
    assert set(_names(_list(path, kinds=("education",)))) == {
        "성남시 박물관",
        "여수동 100% 친환경 센터",
        "성남시 문화복합시설",
    }
    assert len(_list(path, kinds=("education", "local")).rows) == 6
    assert _list(path, kinds=("public",)).rows == []


def test_kind_chips_show_on_the_list_and_in_the_conditions(world):
    path, _ = world
    text = _text(_client(path).get("/?kind=local"))
    assert 'name="kind" value="local" checked' in text
    assert "공공기관·지방공기업" in text
    assert "지자체" in text


def test_list_reports_truncation_instead_of_dropping_rows_silently(world, monkeypatch):
    monkeypatch.setattr("nara.web.query.LIST_LIMIT", 2)
    result = _list(world[0])
    assert len(result.rows) == 2
    assert result.matched == 6
    assert result.truncated is True


def test_list_keeps_the_last_department_that_had_a_name(world):
    """가장 최근 조회에서 부서를 못 찾았다고 앞서 찾은 부서를 지우지 않는다."""
    path, ids = world
    conn = connect(path)
    for when, dept in (("2026-09-01T00:00:00", "체육진흥과"), ("2026-09-10T00:00:00", "")):
        conn.execute(
            "INSERT INTO dept_check (project_id, exec_dept, decided_by, checked_at) "
            "VALUES (?, ?, 'imported', ?)",
            (ids["gym"], dept, when),
        )
    conn.commit()
    conn.close()
    row = next(r for r in _list(path).rows if r["id"] == ids["gym"])
    assert row["exec_dept"] == "체육진흥과"


def test_project_detail_is_none_for_an_unknown_id(world):
    assert _detail(world[0], 999999) is None


def test_project_detail_lists_every_notice_newest_first_with_awards(world):
    """재공고가 있으면 무슨 일이 있었는지 상세에서 다 보여야 한다. 목록은 최신 하나만 보인다."""
    path, ids = world
    d = _detail(path, ids["welfare"])
    assert [n["bid_no"] for n in d.notices] == ["N2B", "N2A"]
    assert d.notices[0]["winner"] == "가건축"
    assert d.notices[1]["winner"] is None
    assert d.project["org_name"] == "전북특별자치도 완주군"


def test_project_detail_shows_the_whole_verdict_history_newest_first(world):
    """status_check는 쌓이는 표인데 파이프라인은 최신 한 줄만 쓴다. 이력은 여기서 처음 보인다."""
    path, ids = world
    conn = connect(path)
    _verdict(
        conn,
        ids["gym"],
        BUILDING,
        when="2026-09-25T09:00:00",
        decided_by="news",
        reason="착공·기공식 보도",
    )
    conn.commit()
    conn.close()
    d = _detail(path, ids["gym"])
    assert [(h.verdict, h.decided_by) for h in d.history] == [(BUILDING, "뉴스"), (BEFORE, "규칙")]
    assert d.history[0].reason == "착공·기공식 보도"


def test_project_detail_shows_an_unfamiliar_decider_as_is(world):
    """모르는 값을 지우지 않는다. 그대로 보여야 무엇이 들어왔는지 안다."""
    path, ids = world
    conn = connect(path)
    _verdict(conn, ids["culture"], UNKNOWN, decided_by="robot")
    conn.commit()
    conn.close()
    assert _detail(path, ids["culture"]).history[0].decided_by == "robot"


def test_project_detail_reads_the_evidence_url(world):
    path, ids = world
    conn = connect(path)
    _verdict(conn, ids["culture"], BUILDING, evidence_json='{"url": "https://news.example.com/1"}')
    conn.commit()
    conn.close()
    assert _detail(path, ids["culture"]).history[0].evidence_url == "https://news.example.com/1"


def test_project_detail_survives_broken_evidence_json(world):
    """근거가 깨졌다고 상세 화면이 죽으면 그 사업의 나머지 자료까지 못 본다."""
    path, ids = world
    conn = connect(path)
    for i, raw in enumerate(['{"url": ', '["https://x"]', '{"url": 3}', "{}", None]):
        _verdict(
            conn,
            ids["culture"],
            UNKNOWN,
            when=f"2026-09-2{i}T09:00:00",
            reason=f"r{i}",
            evidence_json=raw,
        )
    conn.commit()
    conn.close()
    d = _detail(path, ids["culture"])
    assert len(d.history) == 5
    assert all(h.evidence_url == "" for h in d.history)


def test_project_detail_never_links_a_script_url(world):
    """자동 이스케이프는 href의 'javascript:'를 막지 못한다. 근거는 뉴스·LLM에서 온다."""
    path, ids = world
    conn = connect(path)
    _verdict(conn, ids["culture"], BUILDING, evidence_json='{"url": "javascript:alert(1)"}')
    conn.execute("UPDATE notice SET url = ? WHERE bid_no = 'N6'", (" JavaScript:alert(1)",))
    conn.commit()
    conn.close()
    d = _detail(path, ids["culture"])
    assert d.history[0].evidence_url == ""
    assert d.notices[0]["url"] == ""


def test_safe_url_keeps_web_addresses_only():
    assert safe_url("https://a.kr/x") == "https://a.kr/x"
    assert safe_url("HTTP://A.KR") == "HTTP://A.KR"
    for bad in ("javascript:alert(1)", "data:text/html,x", "//evil.example", "ftp://x", "", None):
        assert safe_url(bad) == "", bad


def test_project_detail_prices_energy_and_names_what_it_could_not_price(world):
    """estimate_cost는 단가표에 없는 에너지원을 빼고 합한다. 합계만 보이면 왜 적은지 모른다."""
    path, ids = world
    conn = connect(path)
    for source, kw in (("PV", 20.0), ("풍력", 10.0)):
        conn.execute(
            "INSERT INTO energy_plan (project_id, source_type, capacity_kw, entered_by, "
            "updated_at) VALUES (?, ?, ?, 'imported', ?)",
            (ids["gym"], source, kw, NOW),
        )
    conn.commit()
    conn.close()
    d = _detail(path, ids["gym"])
    assert [(e.source_type, e.cost) for e in d.energy] == [("PV", 50_000_000), ("풍력", None)]
    assert d.energy_total == 50_000_000
    assert d.energy_unpriced == ["풍력"]


def test_project_detail_lists_departments_newest_first(world):
    path, ids = world
    conn = connect(path)
    for when, dept in (
        ("2026-09-01T00:00:00", "체육진흥과"),
        ("2026-09-10T00:00:00", "문화체육과"),
    ):
        conn.execute(
            "INSERT INTO dept_check (project_id, exec_dept, decided_by, checked_at) "
            "VALUES (?, ?, 'imported', ?)",
            (ids["gym"], dept, when),
        )
    conn.commit()
    conn.close()
    assert [r["exec_dept"] for r in _detail(path, ids["gym"]).depts] == ["문화체육과", "체육진흥과"]


def _run(conn, command, status, started_at):
    conn.execute(
        "INSERT INTO run_log (command, started_at, status) VALUES (?, ?, ?)",
        (command, started_at, status),
    )


def test_last_runs_names_every_stage_even_one_that_never_ran(world):
    """한 번도 돌지 않은 단계가 화면에서 사라지면 '멈춘 줄 모르는' 사고가 그대로다."""
    with closing(open_readonly(world[0])) as conn:
        runs = last_runs(conn, now=RUNS_NOW)
    assert [r.label for r in runs] == ["수집", "낙찰 조회", "진행현황", "실행부서", "백업"]
    for r in runs:
        assert (r.started_at, r.status_label, r.healthy) == (None, "실행 기록 없음", False)


def test_last_runs_reports_the_latest_run_of_each_stage(world):
    path, _ = world
    conn = connect(path)
    _run(conn, "collect", "ok", "2026-09-20T06:10:00")
    _run(conn, "collect", "partial", "2026-09-26T06:10:00")
    _run(conn, "enrich award", "ok", "2026-09-26T06:14:00")
    _run(conn, "enrich status", None, "2026-09-26T06:20:00")
    _run(conn, "backfill", "error", "2026-09-26T07:00:00")
    _run(conn, "migrate tsv", "ok", "2026-09-26T08:00:00")
    conn.commit()
    conn.close()
    with closing(open_readonly(path)) as conn:
        runs = {r.label: r for r in last_runs(conn, now=RUNS_NOW)}
    assert (runs["수집"].started_at, runs["수집"].status_label) == (
        "2026-09-26T06:10:00",
        "일부 실패",
    )
    assert runs["수집"].healthy is False
    assert (runs["낙찰 조회"].status_label, runs["낙찰 조회"].healthy) == ("정상", True)
    # 프로세스가 죽으면 run_log의 마무리가 돌지 못해 status가 비어 남는다
    assert runs["진행현황"].status_label == "끝나지 않음"
    # 이관은 파이프라인 단계가 아니다. 소급 수집은 사람이 한 번 돌리는 일이라
    # 스케줄 감시 대상이 아니다 — 넣으면 늘 빨갛게 떠 경고를 무시하게 만든다
    assert set(runs) == {"수집", "낙찰 조회", "진행현황", "실행부서", "백업"}


def test_last_runs_flags_a_scheduled_stage_that_stopped_running(world):
    """스케줄러가 멈추면 run_log에 새 줄이 안 생긴다. 상태만 보면 열흘 전 '정상'이 계속 정상이다.

    72시간은 금요일 15시 뒤 월요일 9시(66시간)를 멈춤으로 잘못 알리지 않는 한계다.
    """
    path, _ = world
    conn = connect(path)
    _run(conn, "collect", "ok", "2026-09-17T18:10:54")
    _run(conn, "enrich award", "ok", "2026-09-24T09:00:00")
    _run(conn, "enrich status", "ok", "2026-09-24T08:59:00")
    conn.commit()
    conn.close()
    with closing(open_readonly(path)) as conn:
        runs = {r.label: r for r in last_runs(conn, now=RUNS_NOW)}
    assert runs["수집"].healthy is False
    assert runs["수집"].status_label == "정상 · 3일 넘게 실행 없음"
    assert (runs["낙찰 조회"].healthy, runs["낙찰 조회"].status_label) == (True, "정상")
    assert runs["진행현황"].healthy is False


def test_org_options_puts_focus_orgs_first(world):
    with closing(open_readonly(world[0])) as conn:
        names = [o["name"] for o in org_options(conn)]
    assert names == ["전북특별자치도 완주군", "경기도 성남시"]


SECRET = "test-secret-key"
TEST_EMAIL = "tester@example.com"
TEST_PASSWORD = "correct horse battery"
ORIGIN = {"Origin": "http://localhost"}


def _ensure_user(path, email=TEST_EMAIL, name="시험", password=TEST_PASSWORD):
    conn = connect(path)
    try:
        if not conn.execute("SELECT 1 FROM app_user WHERE email = ?", (email,)).fetchone():
            add_user(conn, email, name, NOW)
        conn.execute(
            "UPDATE app_user SET password_hash = ?, must_change = 0 WHERE email = ?",
            (generate_password_hash(password, method="scrypt"), email),
        )
        conn.commit()
    finally:
        conn.close()


def _app(path, **config):
    app = create_app(path, secret_key=SECRET, settings=SETTINGS)
    app.testing = True
    app.config.update(config)
    return app


def _login(client, path, email=TEST_EMAIL, password=TEST_PASSWORD):
    if path.exists():  # 없는 DB에 connect하면 파일이 생긴다
        _ensure_user(path, email=email, password=password)
    return client.post("/login", data={"email": email, "password": password}, headers=ORIGIN)


def _env_file(tmp_path, **values):
    path = tmp_path / ".env"
    pairs = {"NARA_SECRET_KEY": "test-secret-key", **values}
    path.write_text("".join(f"{k}={v}\n" for k, v in pairs.items()), encoding="utf-8")
    return path


def _client(path, **config):
    client = _app(path, **config).test_client()
    _login(client, path)
    return client


def _text(resp):
    return resp.get_data(as_text=True)


def _header_link(text, label):
    """열 머리 링크의 쿼리 인자. 템플릿은 &를 &amp;로 이스케이프한다."""
    href = re.search(rf'href="([^"]*)">{label}</a>', text).group(1)
    return parse_qs(urlsplit(html.unescape(href)).query)


def test_list_page_shows_every_project_and_the_counts(world):
    resp = _client(world[0]).get("/")
    assert resp.status_code == 200
    text = _text(resp)
    assert "6건 중 6건" in text
    for name in (
        "완주군 다목적체육관",
        "완주군 종합사회복지관",
        "성남시 박물관",
        "완주 풍류체험관",
        "여수동 100% 친환경 센터",
        "성남시 문화복합시설",
    ):
        assert name in text


def test_list_page_shows_why_a_row_matched_by_notice_title(world):
    """목록엔 사업명만 보인다. 공고명으로만 걸린 행은 왜 걸렸는지 적어야 한다."""
    assert "공고명: 성남시 체육관 리모델링" in _text(_client(world[0]).get("/?q=체육"))


def test_list_page_says_how_many_sheet_projects_a_date_filter_dropped(world):
    text = _text(_client(world[0]).get("/?from=2026-01-01"))
    assert "6건 중 3건" in text
    assert "공고가 없는 사업 2건이 제외되었습니다" in text


def test_list_page_explains_ignored_input_instead_of_failing(world):
    resp = _client(world[0]).get("/?from=어제&sort=evil&org=abc")
    assert resp.status_code == 200
    text = _text(resp)
    assert "시작일 형식이 맞지 않아 무시했습니다" in text
    assert "쓸 수 없어 공고일로 바꿨습니다" in text
    assert "쓸 수 없어 무시했습니다" in text


def test_sort_links_keep_the_conditions_and_flip_the_current_column(world):
    """URL이 곧 상태다. 열 머리를 눌러도 걸어 둔 조건이 남아야 한다."""
    client = _client(world[0])
    text = _text(client.get("/?q=성남"))
    # 다른 열을 누르면 그 열의 오름차순으로 간다
    assert _header_link(text, "사업명") == {"q": ["성남"], "sort": ["name"], "desc": ["0"]}
    # 지금 정렬 중인 열을 누르면 방향이 뒤집힌다
    text = _text(client.get("/?q=성남&sort=notice_date&desc=0"))
    assert _header_link(text, "공고일")["desc"] == ["1"]


def test_list_page_marks_a_stage_that_never_ran(world):
    assert "실행 기록 없음" in _text(_client(world[0]).get("/"))


def test_detail_page_shows_all_notices_and_the_history(world):
    path, ids = world
    text = _text(_client(path).get(f"/project/{ids['welfare']}"))
    assert "공고 2건" in text
    assert "완주군 종합사회복지관 설계용역(재공고)" in text
    assert "가건축" in text
    assert "규칙" in text


def test_detail_page_is_404_for_an_unknown_or_non_numeric_id(world):
    client = _client(world[0])
    assert client.get("/project/999999").status_code == 404
    assert client.get("/project/abc").status_code == 404
    # SQLite 정수 범위를 넘으면 바인딩에서 터져 500이 된다
    assert client.get("/project/99999999999999999999").status_code == 404


def test_pages_escape_markup_that_comes_from_the_data(world):
    """사업명·기사 제목은 밖에서 온 글이다. 그대로 그리면 스크립트가 실행된다."""
    path, _ = world
    conn = connect(path)
    org_id = upsert_org(conn, "전북특별자치도 완주군", SETTINGS, NOW)
    project_id = ensure_project(conn, org_id, "<script>alert(1)</script>", "manual", NOW)
    conn.close()
    client = _client(path)
    for url in ("/", f"/project/{project_id}"):
        text = _text(client.get(url))
        assert "&lt;script&gt;" in text
        assert "<script>alert(1)" not in text


def test_detail_page_does_not_link_a_script_url(world):
    path, ids = world
    conn = connect(path)
    _verdict(conn, ids["culture"], BUILDING, evidence_json='{"url": "javascript:alert(1)"}')
    conn.commit()
    conn.close()
    assert "javascript:" not in _text(_client(path).get(f"/project/{ids['culture']}")).lower()


def test_the_app_opens_the_database_read_only(world):
    """스펙: 앱이 연 연결로 INSERT를 시도해 거부되는 것을 확인한다.

    누군가 open_readonly를 connect로 바꾸면 이 테스트가 깨진다.
    """
    app = _app(world[0])
    with app.app_context():
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            get_conn().execute("INSERT INTO app_state (key, value) VALUES ('x', 'y')")


def test_a_missing_database_is_reported_not_crashed(tmp_path):
    """서버를 띄운 뒤 DB 파일이 사라진 경우다. 추적 화면 대신 이유를 말한다."""
    resp = _client(tmp_path / "gone.db").get("/")
    assert resp.status_code == 503
    assert "DB 파일이 없다" in _text(resp)
    assert not (tmp_path / "gone.db").exists()


def test_serve_refuses_a_missing_database(tmp_path):
    """오타 난 경로에 빈 DB를 만들고 '0건'을 보이면 안 된다."""
    missing = tmp_path / "gone.db"
    result = CliRunner().invoke(cli_app, ["serve", "--db", str(missing)])
    assert result.exit_code == 1
    assert "DB 파일이 없다" in result.output
    assert not missing.exists()


def test_serve_binds_to_this_computer_only_without_the_debugger(world, monkeypatch, tmp_path):
    """127.0.0.1 밖에 열면 3단계 전에 외부에 노출된다.

    debug=True는 브라우저에서 파이썬 코드를 실행하는 디버거를 연다.
    """
    seen = {}
    monkeypatch.setattr(Flask, "run", lambda self, **kw: seen.update(kw))
    result = CliRunner().invoke(
        cli_app,
        ["serve", "--db", str(world[0]), "--port", "8123", "--env", str(_env_file(tmp_path))],
    )
    assert result.exit_code == 0, result.output
    assert seen == {"host": "127.0.0.1", "port": 8123, "debug": False}


def test_serve_rejects_an_out_of_range_port(world):
    result = CliRunner().invoke(cli_app, ["serve", "--db", str(world[0]), "--port", "70000"])
    assert result.exit_code != 0


def test_list_page_marks_the_column_it_is_sorted_by(world):
    """열 머리만 보고 지금 무엇으로 어느 방향 정렬 중인지 알 수 있어야 한다."""
    text = _text(_client(world[0]).get("/?sort=name&desc=0"))
    assert re.search(r'<th aria-sort="ascending"><a href="[^"]*">사업명</a>', text)
    assert text.count("aria-sort=") == 1


def _post(client, url, data, origin="http://localhost"):
    headers = {"Origin": origin} if origin else {}
    return client.post(url, data=data, headers=headers)


def _info(**changes):
    base = {
        key: ""
        for key in (
            "address",
            "start_date",
            "end_date",
            "floor_area",
            "zeb_grade",
            "re_ratio",
            "etc_cert",
            "guide_equip",
            "note",
            "winner",
            "award_date",
        )
    }
    return {**base, **changes}


def test_edit_link_opens_the_form_for_that_section_only(world):
    path, ids = world
    text = _text(_client(path).get(f"/project/{ids['culture']}?edit=info"))
    assert 'name="floor_area"' in text
    assert 'name="reason"' not in text


def test_saving_info_redirects_and_says_what_changed(world):
    path, ids = world
    client = _client(path)
    resp = _post(client, f"/project/{ids['culture']}/edit/info", _info(floor_area="1,234.5"))
    assert resp.status_code == 302
    text = _text(client.get(resp.headers["Location"]))
    assert "바꾼 칸: 연면적" in text
    assert "수정 이력 1건" in text


def test_invalid_info_is_shown_again_with_the_input_and_the_reason(world):
    path, ids = world
    resp = _post(
        _client(path),
        f"/project/{ids['culture']}/edit/info",
        _info(start_date="2026-05-01", end_date="2026-04-01"),
    )
    assert resp.status_code == 422
    text = _text(resp)
    assert "준공일이 착공일보다 빠릅니다" in text
    assert 'value="2026-05-01"' in text


def test_a_human_verdict_is_marked_locked_and_release_unlocks_it(world):
    path, ids = world
    client = _client(path)
    url = f"/project/{ids['gym']}"
    _post(client, f"{url}/edit/verdict", {"verdict": BUILDING, "reason": "현장 확인"})
    assert "자동 판정이 이 사업을 건너뜁니다" in _text(client.get(url))
    # 사람이 정한 값은 배지 옆 "수동" 표시(.by-human)다 — UI v2에서 "(사람)"을 대신한다
    assert '<span class="by-human">수동</span>' in _text(client.get("/?q=다목적체육관"))
    assert _post(client, f"{url}/release", {}).status_code == 302
    text = _text(client.get(url))
    assert "자동 판정이 이 사업을 건너뜁니다" not in text
    assert "잠금 해제" in text


def test_department_can_be_picked_from_a_candidate(world):
    path, ids = world
    conn = connect(path)
    cid = conn.execute(
        "INSERT INTO dept_check (project_id, exec_dept, snippet, decided_by, checked_at) "
        "VALUES (?, '체육진흥과', '부서장 홍길동', 'imported', ?)",
        (ids["gym"], NOW),
    ).lastrowid
    conn.commit()
    conn.close()
    client = _client(path)
    _post(client, f"/project/{ids['gym']}/edit/dept", {"pick": str(cid), "exec_dept": ""})
    conn = connect(path)
    row = conn.execute(
        "SELECT exec_dept, decided_by FROM dept_check ORDER BY id DESC LIMIT 1"
    ).fetchone()
    conn.close()
    assert tuple(row) == ("체육진흥과", "human")


def _energy_codes(path, project_id):
    conn = connect(path)
    rows = conn.execute(
        "SELECT source_type, capacity_kw FROM energy_plan WHERE project_id = ? ORDER BY id",
        (project_id,),
    ).fetchall()
    conn.close()
    return [tuple(r) for r in rows]


def test_energy_form_adds_and_removes_lines(world):
    path, ids = world
    client = _client(path)
    url = f"/project/{ids['gym']}/edit/energy"
    _post(
        client,
        url,
        {
            "source": ["태양광", "지열", ""],
            "kind": ["PV", "지열", ""],
            "capacity": ["20", "10", ""],
        },
    )
    _post(client, url, {"source": ["태양광", ""], "kind": ["PV", ""], "capacity": ["20", ""]})
    assert _energy_codes(path, ids["gym"]) == [("PV", 20.0)]


def test_energy_form_offers_each_form_with_its_source_and_price(world):
    """화면이 고른 에너지원의 형식만 남기고 용량 × 단가를 바로 보여 주려면 둘 다 있어야 한다."""
    path, ids = world
    client = _client(path)
    _post(
        client,
        f"/project/{ids['gym']}/edit/energy",
        {"source": ["태양광"], "kind": ["BIPV"], "capacity": ["20"]},
    )
    text = _text(client.get(f"/project/{ids['gym']}?edit=energy"))
    assert re.search(r'<option value="태양광" selected>태양광</option>', text)
    assert re.search(
        r'<option value="BIPV" data-source="태양광" data-price="5000000" selected>BIPV</option>',
        text,
    )
    assert 'data-source="태양광" data-price="1000000">집광채광</option>' in text
    assert 'data-source="지열" data-price="2500000">수직밀폐형</option>' in text


def test_energy_form_keeps_a_wrong_pair_and_says_why(world):
    path, ids = world
    resp = _post(
        _client(path),
        f"/project/{ids['gym']}/edit/energy",
        {"source": ["지열"], "kind": ["PV"], "capacity": ["7"]},
    )
    assert resp.status_code == 422
    text = _text(resp)
    assert "형식을 고르세요" in text
    assert 'value="7"' in text
    assert _energy_codes(path, ids["gym"]) == []


def test_detail_shows_source_form_capacity_and_installation_cost(world):
    path, ids = world
    client = _client(path)
    _post(
        client,
        f"/project/{ids['gym']}/edit/energy",
        {"source": ["태양광"], "kind": ["집광채광"], "capacity": ["10"]},
    )
    text = _text(client.get(f"/project/{ids['gym']}"))
    assert "<th>에너지원</th><th>형식</th><th>용량</th><th>설치비</th>" in text
    row = r"<td>태양광</td><td>집광채광</td><td>10(\.0)? kW</td><td>10,000,000원</td>"
    assert re.search(row, text)


def test_price_page_lists_every_kind_and_is_linked_from_every_page(world):
    path, _ = world
    client = _client(path)
    assert 'href="/prices"' in _text(client.get("/"))
    text = _text(client.get("/prices"))
    assert re.search(r"<td>태양광</td><td>집광채광</td>\s*<td>.*value=\"1,000,000\"", text)
    assert text.count('name="price"') == 6


def test_changing_a_price_changes_every_estimate(world):
    path, ids = world
    client = _client(path)
    _post(
        client,
        f"/project/{ids['gym']}/edit/energy",
        {"source": ["태양광"], "kind": ["PV"], "capacity": ["10"]},
    )
    codes = ["BIPV", "PV", "집광채광", "지열", "PEMFC", "SOFC"]
    prices = ["5,000,000", "3,000,000", "1,000,000", "2,500,000", "32,000,000", "98,250,000"]
    resp = _post(client, "/prices", {"code": codes, "price": prices})
    assert resp.status_code == 302
    page = _text(client.get(resp.headers["Location"]))
    assert "단가를 고쳤습니다: PV" in page
    assert "<td>30,000,000원</td>" in _text(client.get(f"/project/{ids['gym']}"))


def test_a_bad_price_is_shown_again_with_the_reason(world):
    path, _ = world
    codes = ["BIPV", "PV", "집광채광", "지열", "PEMFC", "SOFC"]
    prices = ["5,000,000", "abc", "1,000,000", "2,500,000", "32,000,000", "98,250,000"]
    resp = _post(_client(path), "/prices", {"code": codes, "price": prices})
    assert resp.status_code == 422
    text = _text(resp)
    assert "1 이상의 정수로 적으세요" in text
    assert 'value="abc"' in text


def test_a_post_from_another_site_is_refused(world):
    """다른 웹사이트가 내 브라우저로 127.0.0.1에 저장을 보내는 공격(CSRF)이다."""
    path, ids = world
    client = _client(path)
    url = f"/project/{ids['culture']}/edit/info"
    assert _post(client, url, _info(note="x"), origin="http://evil.example").status_code == 403
    assert _post(client, url, _info(note="x"), origin=None).status_code == 403
    same = client.post(url, data=_info(note="x"), headers={"Sec-Fetch-Site": "same-origin"})
    assert same.status_code == 302


def test_an_unknown_host_is_refused(world):
    """DNS 리바인딩으로 외부 페이지가 이 화면을 읽는 것을 막는다."""
    assert _client(world[0]).get("/", headers={"Host": "evil.example"}).status_code == 400


def test_an_unknown_edit_section_is_404(world):
    path, ids = world
    assert _post(_client(path), f"/project/{ids['gym']}/edit/evil", {}).status_code == 404


def test_saving_while_the_collector_writes_keeps_the_input(world):
    path, ids = world
    client = _client(path, WRITE_TIMEOUT=0.2)
    blocker = sqlite3.connect(path)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        resp = _post(client, f"/project/{ids['culture']}/edit/info", _info(floor_area="777"))
    finally:
        blocker.rollback()
        blocker.close()
    assert resp.status_code == 503
    text = _text(resp)
    assert "수집이 DB를 쓰고 있습니다" in text
    assert 'value="777"' in text


def test_serve_prepares_the_new_tables_on_an_older_database(world, monkeypatch, tmp_path):
    """1단계 때 만든 DB에는 수정 기록 표가 없다. 저장하면 500이 난다."""
    path, _ = world
    conn = connect(path)
    conn.execute("DROP TABLE edit_log")
    conn.commit()
    conn.close()
    monkeypatch.setattr(Flask, "run", lambda self, **kw: None)
    env = str(_env_file(tmp_path))
    result = CliRunner().invoke(cli_app, ["serve", "--db", str(path), "--env", env])
    assert result.exit_code == 0, result.output
    conn = connect(path)
    assert conn.execute("SELECT COUNT(*) FROM edit_log").fetchone()[0] == 0
    conn.close()


def test_release_while_the_collector_writes_says_so(world):
    path, ids = world
    client = _client(path, WRITE_TIMEOUT=0.2)
    url = f"/project/{ids['gym']}"
    _post(client, f"{url}/edit/verdict", {"verdict": BUILDING, "reason": "현장 확인"})
    blocker = sqlite3.connect(path)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        resp = _post(client, f"{url}/release", {})
    finally:
        blocker.rollback()
        blocker.close()
    assert resp.status_code == 503
    assert "수집이 DB를 쓰고 있습니다" in _text(resp)


def test_release_does_not_claim_success_when_nothing_was_locked(world):
    path, ids = world
    client = _client(path)
    resp = _post(client, f"/project/{ids['gym']}/release", {})
    assert "released" not in resp.headers["Location"]


def test_every_page_asks_for_login_first(world):
    path, ids = world
    client = _app(path).test_client()
    for url in ("/", f"/project/{ids['gym']}"):
        resp = client.get(url)
        assert resp.status_code == 302
        assert resp.headers["Location"].startswith("/login")
    post = client.post(f"/project/{ids['gym']}/edit/info", data={}, headers=ORIGIN)
    assert post.status_code == 302


def test_login_failures_share_one_message(world):
    path, _ = world
    _ensure_user(path)
    client = _app(path).test_client()
    for email, password in ((TEST_EMAIL, "wrong one"), ("nobody@example.com", TEST_PASSWORD)):
        resp = client.post("/login", data={"email": email, "password": password}, headers=ORIGIN)
        assert resp.status_code == 401
        assert BAD_LOGIN in _text(resp)


def test_login_locks_after_five_failures(world):
    path, _ = world
    _ensure_user(path)
    client = _app(path).test_client()
    for _ in range(5):
        client.post("/login", data={"email": TEST_EMAIL, "password": "x"}, headers=ORIGIN)
    assert LOCKED in _text(_login(client, path))


def test_login_goes_back_to_the_page_only_inside_this_site(world):
    """로그인 화면이 남의 사이트로 튕기는 발판이 되면 안 된다."""
    path, ids = world
    _ensure_user(path)
    inside = f"/project/{ids['gym']}"
    for nxt, expected in (
        (inside, inside),
        ("//evil.example", "/"),
        ("https://evil.example", "/"),
        ("/\\evil.example", "/"),
    ):
        client = _app(path).test_client()
        resp = client.post(
            "/login",
            data={"email": TEST_EMAIL, "password": TEST_PASSWORD, "next": nxt},
            headers=ORIGIN,
        )
        assert resp.headers["Location"] == expected, nxt


def test_a_temporary_password_must_be_changed_first(world):
    path, _ = world
    conn = connect(path)
    temp = add_user(conn, "new@example.com", "신입", NOW)
    conn.close()
    client = _app(path).test_client()
    client.post("/login", data={"email": "new@example.com", "password": temp}, headers=ORIGIN)
    assert client.get("/").headers["Location"] == "/password"
    resp = client.post(
        "/password",
        data={"current": temp, "new": "brand new pass", "confirm": "brand new pass"},
        headers=ORIGIN,
    )
    assert resp.status_code == 302
    assert client.get("/").status_code == 200


def test_password_form_explains_a_mismatch(world):
    path, _ = world
    client = _client(path)
    resp = client.post(
        "/password",
        data={"current": TEST_PASSWORD, "new": "long enough 1", "confirm": "long enough 2"},
        headers=ORIGIN,
    )
    assert resp.status_code == 422
    assert "새 비밀번호 두 칸이 다릅니다" in _text(resp)


def test_logout_ends_the_session(world):
    path, _ = world
    client = _client(path)
    assert client.get("/").status_code == 200
    assert "시험" in _text(client.get("/"))
    client.post("/logout", headers=ORIGIN)
    assert client.get("/").status_code == 302


def test_a_disabled_account_loses_its_session(world):
    path, _ = world
    client = _client(path)
    conn = connect(path)
    conn.execute("UPDATE app_user SET active = 0")
    conn.commit()
    conn.close()
    assert client.get("/").status_code == 302


def test_the_app_refuses_to_start_without_a_secret_key(world):
    with pytest.raises(ValueError, match="NARA_SECRET_KEY"):
        create_app(world[0], secret_key="")


def test_behind_caddy_https_origin_is_accepted(world):
    """Caddy 뒤에서는 요청이 http로 들어온다. https Origin과 어긋나면 모든 저장이 403이 된다."""
    path, _ = world
    _ensure_user(path)
    app = create_app(path, secret_key=SECRET, host="nara.example.org")
    app.testing = True
    client = app.test_client()
    resp = client.post(
        "/login",
        data={"email": TEST_EMAIL, "password": TEST_PASSWORD},
        headers={
            "Host": "nara.example.org",
            "Origin": "https://nara.example.org",
            "X-Forwarded-Proto": "https",
        },
    )
    assert resp.status_code == 302
    assert "Secure" in resp.headers["Set-Cookie"]


def _tester_id(path):
    conn = connect(path)
    uid = conn.execute("SELECT id FROM app_user WHERE email = ?", (TEST_EMAIL,)).fetchone()[0]
    conn.close()
    return uid


def test_every_web_change_records_who_made_it(world):
    path, ids = world
    client = _client(path)
    url = f"/project/{ids['gym']}"
    _post(client, f"/project/{ids['culture']}/edit/info", _info(floor_area="500"))
    _post(client, f"{url}/edit/verdict", {"verdict": BUILDING, "reason": "현장 확인"})
    _post(client, f"{url}/release", {})
    conn = connect(path)
    rows = conn.execute("SELECT field, user_id FROM edit_log ORDER BY id").fetchall()
    conn.close()
    uid = _tester_id(path)
    assert [tuple(r) for r in rows] == [
        ("floor_area", uid),
        ("verdict", uid),
        ("verdict_release", uid),
    ]


def test_edit_history_shows_names_and_marks_older_records(world):
    path, ids = world
    client = _client(path)
    conn = connect(path)
    conn.execute(
        "INSERT INTO edit_log (project_id, field, old_value, new_value, edited_at) "
        "VALUES (?, 'note', NULL, '옛 기록', '2026-09-27T09:00:00')",
        (ids["culture"],),
    )
    conn.commit()
    conn.close()
    _post(client, f"/project/{ids['culture']}/edit/info", _info(floor_area="500"))
    text = _text(client.get(f"/project/{ids['culture']}"))
    assert "시험" in text
    assert "(2단계 기록)" in text


def _version(client, project_id, section):
    page = _text(client.get(f"/project/{project_id}?edit={section}"))
    return re.search(r'name="version" value="([0-9a-f]+)"', page).group(1)


def test_a_second_save_on_a_stale_form_is_refused(world):
    """두 사람이 같은 묶음을 연 뒤 차례로 저장하면 나중 사람의 저장이 조용히 덮으면 안 된다."""
    path, ids = world
    pid = ids["culture"]
    first = _client(path)
    _ensure_user(path, email="peer@example.com", name="동료")
    second = _app(path).test_client()
    _login(second, path, email="peer@example.com")
    stale = _version(first, pid, "info")
    fresh = _version(second, pid, "info")
    ok = _post(second, f"/project/{pid}/edit/info", {**_info(floor_area="100"), "version": fresh})
    assert ok.status_code == 302
    resp = _post(first, f"/project/{pid}/edit/info", {**_info(floor_area="200"), "version": stale})
    assert resp.status_code == 409
    text = _text(resp)
    assert "그사이 동료님이 고쳤습니다" in text
    assert 'value="200"' in text
    conn = connect(path)
    assert conn.execute("SELECT floor_area FROM project WHERE id = ?", (pid,)).fetchone()[0] == 100
    conn.close()


def test_a_change_by_collection_is_reported_without_a_name(world):
    path, ids = world
    pid = ids["gym"]
    client = _client(path)
    stale = _version(client, pid, "verdict")
    _verdict_conn = connect(path)
    _verdict(_verdict_conn, pid, BUILDING, when="2026-09-29T09:00:00", decided_by="news")
    _verdict_conn.commit()
    _verdict_conn.close()
    resp = _post(
        client,
        f"/project/{pid}/edit/verdict",
        {"verdict": DONE, "reason": "준공식", "version": stale},
    )
    assert resp.status_code == 409
    assert "그사이 값이 바뀌었습니다" in _text(resp)


def test_a_fresh_version_saves_normally(world):
    path, ids = world
    pid = ids["gym"]
    client = _client(path)
    version = _version(client, pid, "energy")
    resp = client.post(
        f"/project/{pid}/edit/energy",
        data={"source": ["태양광"], "kind": ["PV"], "capacity": ["20"], "version": version},
        headers=ORIGIN,
    )
    assert resp.status_code == 302


def test_serve_refuses_to_start_without_a_secret_key(world, tmp_path):
    env = tmp_path / "empty.env"
    env.write_text("", encoding="utf-8")
    result = CliRunner().invoke(cli_app, ["serve", "--db", str(world[0]), "--env", str(env)])
    assert result.exit_code == 1
    assert "NARA_SECRET_KEY" in result.output


def test_serve_production_uses_waitress_on_this_computer_only(world, tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr("nara.cli.waitress_serve", lambda app, **kw: seen.update(kw))
    env = _env_file(tmp_path, NARA_HOST="nara.example.org")
    result = CliRunner().invoke(
        cli_app,
        ["serve", "--db", str(world[0]), "--env", str(env), "--production", "--port", "8000"],
    )
    assert result.exit_code == 0, result.output
    assert (seen["host"], seen["port"]) == ("127.0.0.1", 8000)


def test_production_server_keeps_the_https_the_proxy_reports(world, tmp_path, monkeypatch):
    """waitress는 믿는 프록시가 없으면 X-Forwarded-Proto를 지운다. 그러면 앱이 요청을 http로 보고
    https Origin과 달라 프록시(Tailscale Funnel·Caddy) 너머의 모든 저장을 403으로 막는다."""
    import http.client
    import threading

    from waitress import create_server

    seen = {}
    monkeypatch.setattr("nara.cli.waitress_serve", lambda app, **kw: seen.update(kw, app=app))
    env = _env_file(tmp_path, NARA_HOST="nara.example.org")
    result = CliRunner().invoke(
        cli_app, ["serve", "--db", str(world[0]), "--env", str(env), "--production"]
    )
    assert result.exit_code == 0, result.output
    options = {k: v for k, v in seen.items() if k not in ("app", "port")}
    server = create_server(seen["app"], **options, port=0)
    threading.Thread(target=server.run, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.effective_port, timeout=10)
        conn.request(
            "POST",
            "/login",
            body="email=nobody%40example.invalid&password=x",
            headers={
                "Host": "nara.example.org",
                "Origin": "https://nara.example.org",
                "X-Forwarded-Proto": "https",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        status = conn.getresponse().status
    finally:
        server.close()
    # 403이면 같은 출처 확인에서 막힌 것이다. 없는 계정이라 로그인 실패(401)가 나와야 맞다.
    assert status == 401


def test_deploy_files_hold_no_secret_values():
    """저장소는 공개다. 배포 파일에는 이름만 있고 값은 없다."""
    root = Path(__file__).resolve().parents[1] / "deploy"
    text = "\n".join(p.read_text(encoding="utf-8") for p in root.iterdir() if p.is_file())
    for name in ("G2B_API_KEY", "ANTHROPIC_API_KEY", "NARA_SECRET_KEY"):
        # 값처럼 생긴 글자(8자 이상 영숫자)만 잡는다. 만드는 명령 안의 이름은 괜찮다.
        assert not re.search(rf"{name}\s*=\s*[A-Za-z0-9_\-]{{8,}}", text), name


def test_the_version_is_compared_inside_the_write_lock(world, monkeypatch):
    """비교와 저장 사이에 다른 사람이 끼면 나중 저장이 조용히 덮는다.

    쓰기 잠금 안에서 비교해야 한다.
    """
    path, ids = world
    client = _client(path)
    version = _version(client, ids["culture"], "info")
    seen = []
    real = edit.version_of

    def spy(conn, project_id, section):
        seen.append(conn.in_transaction)
        return real(conn, project_id, section)

    monkeypatch.setattr(edit, "version_of", spy)
    _post(
        client,
        f"/project/{ids['culture']}/edit/info",
        {**_info(floor_area="5"), "version": version},
    )
    assert seen[-1] is True


LAN_IP = "192.168.0.10"


def test_serve_lan_opens_to_the_office_network_and_shows_the_address(world, tmp_path, monkeypatch):
    """사내망 공유: 다른 PC가 들어올 수 있게 열고, 알려 줄 주소를 보인다."""
    seen = {}
    monkeypatch.setattr("nara.cli.waitress_serve", lambda app, **kw: seen.update(kw, app=app))
    monkeypatch.setattr("nara.cli._lan_addresses", lambda: (LAN_IP, ["my-pc", LAN_IP]))
    env = str(_env_file(tmp_path))
    result = CliRunner().invoke(
        cli_app, ["serve", "--db", str(world[0]), "--env", env, "--lan", "--port", "8000"]
    )
    assert result.exit_code == 0, result.output
    assert (seen["host"], seen["port"]) == ("0.0.0.0", 8000)
    assert f"http://{LAN_IP}:8000" in result.output
    assert set(seen["app"].config["TRUSTED_HOSTS"]) >= {"my-pc", LAN_IP}


def _lan_client(path):
    _ensure_user(path)
    app = create_app(path, secret_key=SECRET, lan_hosts=["my-pc", LAN_IP])
    app.testing = True
    return app.test_client()


def test_a_colleague_can_log_in_over_the_office_network(world):
    """사내망은 http다. 쿠키에 Secure가 붙으면 브라우저가 쿠키를 버려 로그인이 안 된다."""
    path, _ = world
    client = _lan_client(path)
    lan = {"Host": f"{LAN_IP}:8000", "Origin": f"http://{LAN_IP}:8000"}
    resp = client.post("/login", data={"email": TEST_EMAIL, "password": TEST_PASSWORD}, headers=lan)
    assert resp.status_code == 302
    assert "Secure" not in resp.headers["Set-Cookie"]
    assert client.get("/", headers={"Host": f"{LAN_IP}:8000"}).status_code == 200


def test_the_office_network_mode_still_refuses_other_host_names(world):
    """DNS 리바인딩 방어는 사내망 공유에서도 그대로다."""
    client = _lan_client(world[0])
    assert client.get("/login", headers={"Host": "evil.example"}).status_code == 400


def test_a_candidate_is_never_shown_as_the_department(world):
    """자동 조회가 남긴 후보가 확정값처럼 목록에 뜨면 안 된다."""
    path, ids = world
    conn = connect(path)
    _dept(conn, ids["gym"], "건축과", "2026-09-01T09:00:00")
    _dept(conn, ids["gym"], "문화관광과", "2026-09-28T09:00:00", "rule", confirmed=0)
    _dept(conn, ids["culture"], "도시재생과", "2026-09-28T09:00:00", "rule", confirmed=0)
    conn.commit()
    conn.close()
    rows = {r["id"]: r for r in _list(path).rows}
    assert rows[ids["gym"]]["exec_dept"] == "건축과"
    assert rows[ids["culture"]]["exec_dept"] is None


def _head(conn, project_id, dept, name, position, tel):
    org = conn.execute("SELECT org_id FROM project WHERE id = ?", (project_id,)).fetchone()[0]
    conn.execute(
        "INSERT INTO dept_contact (org_id, dept, head_name, head_position, head_tel, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (org, dept, name, position, tel, NOW),
    )


def test_the_list_shows_the_department_head_under_the_department(world):
    """영업 전화를 걸 사람과 번호를 목록에서 바로 본다."""
    path, ids = world
    conn = connect(path)
    _dept(conn, ids["gym"], "건축과", "2026-09-01T09:00:00")
    _head(conn, ids["gym"], "건축과", "홍길동", "과장", "063-000-0000")
    conn.commit()
    conn.close()
    row = {r["id"]: r for r in _list(path).rows}[ids["gym"]]
    assert (row["head_name"], row["head_position"], row["head_tel"]) == (
        "홍길동", "과장", "063-000-0000"
    )  # fmt: skip
    page = _text(_client(path).get("/"))
    assert "홍길동 과장 · 063-000-0000" in page


def test_the_list_shows_position_and_number_when_the_name_is_not_public(world):
    path, ids = world
    conn = connect(path)
    _dept(conn, ids["gym"], "건축과", "2026-09-01T09:00:00")
    _head(conn, ids["gym"], "건축과", None, "과장", "063-000-0000")
    conn.commit()
    conn.close()
    assert "과장 · 063-000-0000" in _text(_client(path).get("/"))


def test_a_candidate_departments_head_is_not_shown_on_the_list(world):
    """후보 부서의 부서장이 확정 부서의 부서장처럼 보이면 엉뚱한 사람에게 전화한다."""
    path, ids = world
    conn = connect(path)
    _dept(conn, ids["gym"], "건축과", "2026-09-01T09:00:00")
    _dept(conn, ids["gym"], "문화관광과", "2026-09-28T09:00:00", "rule", confirmed=0)
    _head(conn, ids["gym"], "문화관광과", "이몽룡", "과장", "063-000-0009")
    conn.commit()
    conn.close()
    row = {r["id"]: r for r in _list(path).rows}[ids["gym"]]
    assert row["head_tel"] is None
    assert "063-000-0009" not in _text(_client(path).get("/"))


def test_a_new_candidate_does_not_block_a_save_in_progress(world):
    """폼을 연 사이 자동 조회가 후보를 남겨도 확정값은 그대로라 저장이 막히면 안 된다."""
    path, ids = world
    client = _client(path)
    version = _version(client, ids["gym"], "dept")
    conn = connect(path)
    _dept(conn, ids["gym"], "문화관광과", "2026-09-28T09:00:00", "rule", confirmed=0)
    conn.commit()
    conn.close()
    resp = client.post(
        f"/project/{ids['gym']}/edit/dept",
        data={"exec_dept": "건축과", "snippet": "", "version": version},
        headers=ORIGIN,
    )
    assert resp.status_code == 302


def test_a_project_with_only_candidates_is_marked_for_review(world):
    path, ids = world
    conn = connect(path)
    _dept(conn, ids["culture"], "도시재생과", "2026-09-28T09:00:00", "rule", confirmed=0)
    _dept(conn, ids["gym"], "건축과", "2026-09-01T09:00:00")
    _dept(conn, ids["gym"], "문화관광과", "2026-09-28T09:00:00", "rule", confirmed=0)
    conn.commit()
    conn.close()
    client = _client(path)
    rows = {r["id"]: r for r in _list(path).rows}
    assert rows[ids["culture"]]["dept_review"] and not rows[ids["gym"]]["dept_review"]
    only = _list(path, dept_review=True).rows
    assert [r["id"] for r in only] == [ids["culture"]]
    text = _text(client.get("/?dept=review"))
    assert "검토 필요" in text and "실행부서 검토 필요" in text


def test_each_filter_checkbox_has_a_label_of_its_own(world):
    """label 하나에 체크박스가 둘이면 label은 첫째 것만 가리킨다.

    그러면 '실행부서 검토 필요' 글자를 눌러도 '관심기관만'이 켜진다.
    """
    path, _ = world
    text = _text(_client(path).get("/"))
    labels = re.findall(r"<label\b.*?</label>", text, re.S)
    for name in ("focus", "dept"):
        (own,) = [lb for lb in labels if f'name="{name}"' in lb]
        assert own.count('type="checkbox"') == 1


def test_detail_shows_candidates_with_their_source_and_reason(world):
    path, ids = world
    conn = connect(path)
    conn.execute(
        "INSERT INTO dept_check (project_id, exec_dept, snippet, source_file, decided_by, "
        "confirmed, note, checked_at) VALUES (?, '도시재생과', '설계서 열람 문의: 도시재생과', "
        "'N6/1_공고문.hwpx', 'rule', 0, '규칙 후보', '2026-09-28T09:00:00')",
        (ids["culture"],),
    )
    conn.execute(
        "INSERT INTO dept_check (project_id, decided_by, confirmed, note, checked_at) "
        "VALUES (?, 'rule', 0, '첨부 없음', '2026-09-27T09:00:00')",
        (ids["culture"],),
    )
    conn.commit()
    conn.close()
    text = _text(_client(path).get(f"/project/{ids['culture']}"))
    for expected in ("도시재생과", "후보", "규칙", "N6/1_공고문.hwpx", "규칙 후보", "첨부 없음"):
        assert expected in text


def _attachment(path, rel, filename="공고문.pdf", body=b"%PDF-1.4 test"):
    root = path.parent / "attachments"
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(body)
    conn = connect(path)
    cur = conn.execute(
        "INSERT INTO attachment (bid_no, seq, filename, path, status, attempts, downloaded_at) "
        "VALUES ('N6', 1, ?, ?, 'ok', 1, '2026-09-28T09:00:00')",
        (filename, rel),
    )
    conn.commit()
    conn.close()
    return cur.lastrowid


def test_a_saved_attachment_is_listed_and_downloads(world):
    path, ids = world
    aid = _attachment(path, "N6/1_공고문.pdf")
    client = _client(path)
    assert "공고문.pdf" in _text(client.get(f"/project/{ids['culture']}"))
    resp = client.get(f"/attachment/{aid}")
    assert resp.status_code == 200
    assert resp.data == b"%PDF-1.4 test"
    assert "attachment" in resp.headers["Content-Disposition"]


def test_attachment_download_needs_login(world):
    path, _ = world
    aid = _attachment(path, "N6/1_공고문.pdf")
    assert _app(path).test_client().get(f"/attachment/{aid}").status_code == 302


def test_attachment_download_never_leaves_the_folder(world):
    """DB에 적힌 경로가 폴더 밖을 가리켜도 내주면 안 된다."""
    path, _ = world
    aid = _attachment(path, "N6/1_공고문.pdf")
    conn = connect(path)
    conn.execute("UPDATE attachment SET path = '../w.db' WHERE id = ?", (aid,))
    conn.commit()
    conn.close()
    client = _client(path)
    assert client.get(f"/attachment/{aid}").status_code == 404
    assert client.get("/attachment/999999").status_code == 404


def test_the_list_shows_the_renewable_plan_instead_of_zeb(world):
    """목록에서 볼 것은 ZEB 등급이 아니라 신재생 계획이다 — 에너지원과 용량을 입력 순서대로."""
    path, ids = world
    conn = connect(path)
    for source, kw in (("PV", 21.96), ("BIPV", 72.6), ("지열", 50.0)):
        conn.execute(
            "INSERT INTO energy_plan (project_id, source_type, capacity_kw, entered_by, "
            "updated_at) VALUES (?, ?, ?, 'imported', ?)",
            (ids["gym"], source, kw, NOW),
        )
    conn.execute("UPDATE project SET zeb_grade = '3등급' WHERE id = ?", (ids["gym"],))
    conn.commit()
    conn.close()
    rows = {r["id"]: r for r in _list(path).rows}
    assert rows[ids["gym"]]["energy"] == "PV 21.96kW, BIPV 72.6kW, 지열 50kW"
    assert rows[ids["culture"]]["energy"] is None
    text = _text(_client(path).get("/"))
    assert "<th>신재생 계획</th>" in text and "<th>ZEB</th>" not in text
    assert "PV 21.96kW, BIPV 72.6kW, 지열 50kW" in text
    assert "3등급" not in text


PRINT_HEADERS = [
    "수요기관", "공고명", "주소", "공고일(예정일)", "낙찰일(개찰일)", "착공일", "준공(예정)일",
    "담당부서", "부서장", "직위", "전화번호", "낙찰업체 설계사무소", "설치계획내용",
    "신재생에너지원별 예상가",
]  # fmt: skip


def _print_world(path, ids):
    conn = connect(path)
    conn.execute(
        "UPDATE project SET address = '전북 완주군 봉동읍 1', start_date = '2026-05-01', "
        "end_date = '2027-12-31' WHERE id = ?",
        (ids["gym"],),
    )
    conn.execute(
        "INSERT INTO dept_check (project_id, exec_dept, head_tel, decided_by, confirmed, "
        "checked_at) VALUES (?, '체육시설과', '063-000-0000', 'imported', 1, ?)",
        (ids["gym"], NOW),
    )
    _verdict(conn, ids["gym"], BEFORE, when="2026-09-28T09:00:00", reason="26.09 착공 예정")
    for source, kw in (("PV", 20.0), ("풍력", 10.0)):
        conn.execute(
            "INSERT INTO energy_plan (project_id, source_type, capacity_kw, entered_by, "
            "updated_at) VALUES (?, ?, ?, 'imported', ?)",
            (ids["gym"], source, kw, NOW),
        )
    conn.commit()
    conn.close()


def test_the_print_view_lays_out_the_sheet_columns(world):
    """사업 조회를 시트 양식대로 A4 가로 표로 출력한다(2026-10-02 사용자 양식).

    진행현황 칸은 PDF에서 뺀다(2026-11-19 사용자 요청). 엑셀에는 남는다.
    """
    path, ids = world
    _print_world(path, ids)
    text = _text(_client(path).get("/print"))
    headers = [
        re.sub(r"<[^>]+>", "", h).strip() for h in re.findall(r"<th\b[^>]*>(.*?)</th>", text, re.S)
    ]
    assert headers == PRINT_HEADERS
    for value in (
        "전북 완주군 봉동읍 1",
        "2026-05-01",
        "2027-12-31",
        "체육시설과",
        "063-000-0000",
        "태양광 고정식: 20.000 kW",
        "풍력: 10.000 kW",
        "PV 50,000,000원",
        "합계 50,000,000원",
        "단가 없음: 풍력",
        "가건축",  # 복지관 낙찰업체
    ):
        assert value in text, value
    assert "26.09 착공 예정" not in text
    assert "size: A4 landscape" in text
    assert "window.print()" in text


def test_the_excel_keeps_the_status_and_carries_the_department_head(world):
    """엑셀은 15칸 그대로다. 부서장 이름·직위·직통번호가 담겨 영업 전화를 걸 수 있다."""
    path, ids = world
    _print_world(path, ids)
    _two_projects_in_one_department(path, ids)
    client = _client(path)
    _post(client, f"/project/{ids['gym']}/edit/dept", _dept_form(client, ids["gym"], **CONTACT))
    resp = client.get("/export.xlsx")
    assert resp.status_code == 200
    ws = load_workbook(BytesIO(resp.data)).active
    header = [c.value for c in ws[1]]
    assert header == [*PRINT_HEADERS, "진행현황"]
    rows = [dict(zip(header, r, strict=True)) for r in ws.iter_rows(min_row=2, values_only=True)]
    gym = next(r for r in rows if r["공고명"] == "완주군 다목적체육관")
    assert (gym["부서장"], gym["직위"], gym["전화번호"]) == ("홍길동", "과장", "063-000-0000")
    assert gym["진행현황"]


def test_the_print_view_follows_the_list_filters(world):
    """목록에서 건 조건 그대로 출력한다 — 관심기관만 걸면 성남시 사업은 빠진다."""
    path, ids = world
    client = _client(path)
    text = _text(client.get("/print?focus=1"))
    assert "완주군 다목적체육관" in text and "성남시 박물관" not in text
    listing = _text(client.get("/?focus=1"))
    assert 'href="/print?focus=1"' in listing


def _hide(client, ids, reason="", next_url="/"):
    return _post(
        client, "/hide", {"pid": [str(i) for i in ids], "reason": reason, "next": next_url}
    )


def test_hidden_projects_leave_the_list_count_and_print(world):
    path, ids = world
    client = _client(path)
    resp = _hide(client, [ids["museum"], ids["gym"]], "도로 공사", next_url="/?focus=1")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/?focus=1")
    page = _text(client.get(resp.headers["Location"]))
    assert "2건을 숨겼습니다" in page
    names = _names(_list(path))
    assert "성남시 박물관" not in names and "완주군 다목적체육관" not in names
    assert _list(path).total == len(ids) - 2
    assert "성남시 박물관" not in _text(client.get("/print"))


def test_hidden_filter_shows_only_hidden_and_can_bring_them_back(world):
    path, ids = world
    client = _client(path)
    _hide(client, [ids["museum"]])
    assert _names(_list(path, hidden=True)) == ["성남시 박물관"]
    page = _text(client.get("/?hidden=1"))
    assert "숨긴 사업만" in page
    assert "선택한 사업 숨김 풀기" in page
    resp = _post(client, "/unhide", {"pid": [str(ids["museum"])], "next": "/?hidden=1"})
    assert resp.status_code == 302
    assert "성남시 박물관" in _names(_list(path))


def test_list_offers_a_checkbox_per_row_to_hide(world):
    path, ids = world
    page = _text(_client(path).get("/"))
    assert f'name="pid" value="{ids["museum"]}"' in page
    assert "선택한 사업 숨기기" in page


def test_detail_says_who_hid_it_and_why_and_offers_to_bring_it_back(world):
    path, ids = world
    client = _client(path)
    resp = _post(client, f"/project/{ids['museum']}/hide", {"hide_reason": "도로 공사"})
    assert resp.status_code == 302
    page = _text(client.get(f"/project/{ids['museum']}"))
    assert "목록에서 숨긴 사업" in page
    assert "도로 공사" in page and "시험" in page
    assert "숨김 풀기" in page


def test_hide_refuses_a_post_from_another_site(world):
    path, ids = world
    client = _client(path)
    url = "/hide"
    data = {"pid": [str(ids["museum"])]}
    assert _post(client, url, data, origin="http://evil.example").status_code == 403
    assert "성남시 박물관" in _names(_list(path))


def test_hide_does_not_redirect_off_site(world):
    path, ids = world
    resp = _hide(_client(path), [ids["museum"]], next_url="//evil.example/")
    assert resp.headers["Location"].endswith("/")
    assert "evil" not in resp.headers["Location"]


def _add_kind(path, source, form):
    conn = connect(path)
    kind_for(conn, source, form)
    conn.commit()
    conn.close()


def test_a_kind_added_later_shows_in_the_form_and_the_price_page(world):
    path, ids = world
    _add_kind(path, "태양열", "평판형")
    client = _client(path)
    form = _text(client.get(f"/project/{ids['gym']}?edit=energy"))
    assert '<option value="태양열">태양열</option>' in form
    assert 'data-source="태양열" data-price="">평판형</option>' in form
    prices = _text(client.get("/prices"))
    assert "<td>태양열</td><td>평판형</td>" in prices
    assert "단가 없음" in prices


NR_ROW = {
    "key": "2026-001",
    "org": "전라북도 완주군",
    "name": "완주 다목적체육관",
    "addr": "",
    "start": "2027-03-01",
    "end": "2028-06-30",
    "dept": "체육진흥과",
    "energy": [{"source": "지열", "form": "수직밀폐형", "capacity_kw": 336.06}],
}


def _nr(path, *rows):
    conn = connect(path)
    try:
        return nr_ingest(conn, list(rows), SETTINGS, NOW)
    finally:
        conn.close()


def _plan_id(path, key):
    conn = connect(path)
    try:
        return conn.execute("SELECT id FROM nr_plan WHERE key = ?", (key,)).fetchone()[0]
    finally:
        conn.close()


def _second_gym(path, ids):
    conn = connect(path)
    org = conn.execute("SELECT org_id FROM project WHERE id = ?", (ids["gym"],)).fetchone()[0]
    ensure_project(conn, org, "완주군 다목적체육관 리모델링", "g2b", NOW)
    conn.close()


def test_a_linked_plan_shows_on_the_project_page(world):
    path, ids = world
    [result] = _nr(path, NR_ROW)
    assert result.project_id == ids["gym"]
    page = _text(_client(path).get(f"/project/{ids['gym']}"))
    assert "<h2>설치계획서</h2>" in page
    assert "2026-001" in page and "지열 수직밀폐형 336.06 kW" in page
    assert "설치계획서" in page and "체육진흥과" in page


def test_a_pending_plan_is_counted_on_the_list_and_listed_on_the_plan_page(world):
    path, ids = world
    _second_gym(path, ids)
    _nr(path, NR_ROW)
    client = _client(path)
    assert "설치계획 확인 필요 1건" in _text(client.get("/"))
    plans = _text(client.get("/nr"))
    assert "완주 다목적체육관" in plans and "확인 필요" in plans
    assert 'href="/nr"' in _text(client.get("/prices"))


def test_a_person_links_a_pending_plan_from_its_page(world):
    path, ids = world
    _second_gym(path, ids)
    _nr(path, NR_ROW)
    plan = _plan_id(path, "2026-001")
    client = _client(path)
    page = _text(client.get(f"/nr/{plan}"))
    assert f'name="project_id" value="{ids["gym"]}"' in page
    resp = _post(client, f"/nr/{plan}/link", {"project_id": str(ids["gym"])})
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/project/{ids['gym']}")
    assert "지열 수직밀폐형 336.06 kW" in _text(client.get(f"/project/{ids['gym']}"))


def test_a_person_can_ignore_a_plan_or_make_a_new_project(world):
    path, _ = world
    _nr(path, {**NR_ROW, "key": "2026-002", "name": "봉동 체험관"})
    plan = _plan_id(path, "2026-002")
    client = _client(path)
    resp = _post(client, f"/nr/{plan}/link", {"new": "1"})
    assert resp.status_code == 302
    assert "봉동 체험관" in _text(client.get(resp.headers["Location"]))
    assert _post(client, f"/nr/{plan}/ignore", {}).status_code == 302
    assert "봉동 체험관" in _text(client.get("/nr?state=ignored"))


def _two_pending_plans(path, ids):
    """사업이 둘로 갈려 둘 다 '확인 필요'로 남는 설치계획서 두 건."""
    _second_gym(path, ids)
    _nr(path, NR_ROW, {**NR_ROW, "key": "2026-003"})
    return _plan_id(path, "2026-001"), _plan_id(path, "2026-003")


def _plan_states(path):
    conn = connect(path)
    try:
        rows = conn.execute("SELECT key, match_state, project_id FROM nr_plan").fetchall()
        return {r["key"]: (r["match_state"], r["project_id"]) for r in rows}
    finally:
        conn.close()


def test_picked_pending_plans_all_become_new_projects_at_once(world):
    path, ids = world
    first, second = _two_pending_plans(path, ids)
    client = _client(path)
    resp = _post(client, "/nr/new", {"plan": [str(first), str(second)]})
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/nr")
    states = _plan_states(path)
    for key in ("2026-001", "2026-003"):
        state, pid = states[key]
        assert state == "human" and pid not in (None, ids["gym"])
    page = _text(client.get("/nr"))
    assert "2건을 새 사업으로 추가했습니다" in page
    assert "확인 필요 0건" in page


def test_bulk_new_leaves_plans_that_are_no_longer_pending_alone(world):
    path, ids = world
    first, second = _two_pending_plans(path, ids)
    client = _client(path)
    assert _post(client, f"/nr/{second}/ignore", {}).status_code == 302
    resp = _post(client, "/nr/new", {"plan": [str(first), str(second), "abc", "99999"]})
    assert resp.status_code == 302
    states = _plan_states(path)
    assert states["2026-001"][0] == "human"
    assert states["2026-003"] == ("ignored", None)
    assert "1건을 새 사업으로 추가했습니다" in _text(client.get("/nr"))


def test_bulk_new_with_nothing_picked_says_so(world):
    path, ids = world
    _two_pending_plans(path, ids)
    client = _client(path)
    assert _post(client, "/nr/new", {}).status_code == 302
    assert "새 사업으로 추가할 설치계획서가 없습니다" in _text(client.get("/nr"))
    assert _plan_states(path)["2026-001"][0] == "pending"


def test_picked_pending_plans_are_all_ignored_at_once(world):
    path, ids = world
    first, second = _two_pending_plans(path, ids)
    client = _client(path)
    resp = _post(client, "/nr/ignore", {"plan": [str(first), str(second)]})
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/nr")
    states = _plan_states(path)
    assert states["2026-001"] == ("ignored", None)
    assert states["2026-003"] == ("ignored", None)
    page = _text(client.get("/nr"))
    assert "2건을 무시했습니다" in page and "확인 필요 0건" in page


def test_bulk_ignore_leaves_plans_that_are_no_longer_pending_alone(world):
    path, ids = world
    first, second = _two_pending_plans(path, ids)
    client = _client(path)
    assert _post(client, "/nr/new", {"plan": [str(second)]}).status_code == 302
    linked = _plan_states(path)["2026-003"]
    resp = _post(client, "/nr/ignore", {"plan": [str(first), str(second), "abc"]})
    assert resp.status_code == 302
    states = _plan_states(path)
    assert states["2026-001"] == ("ignored", None)
    assert states["2026-003"] == linked
    assert "1건을 무시했습니다" in _text(client.get("/nr"))


def test_bulk_ignore_with_nothing_picked_says_so(world):
    path, ids = world
    _two_pending_plans(path, ids)
    client = _client(path)
    assert _post(client, "/nr/ignore", {}).status_code == 302
    assert "무시할 설치계획서가 없습니다" in _text(client.get("/nr"))
    assert _plan_states(path)["2026-001"][0] == "pending"


def test_only_the_pending_tab_has_pick_boxes_and_the_bulk_button(world):
    path, ids = world
    first, _ = _two_pending_plans(path, ids)
    client = _client(path)
    pending = _text(client.get("/nr"))
    assert 'id="pick-all"' in pending
    assert f'name="plan" value="{first}"' in pending
    assert "선택 항목 새 사업으로 추가" in pending
    assert 'formaction="/nr/ignore"' in pending and "선택 항목 무시" in pending
    linked = _text(client.get("/nr?state=auto"))
    assert 'id="pick-all"' not in linked and 'name="plan"' not in linked


def test_plan_actions_refuse_bad_ids_and_other_sites(world):
    path, _ = world
    _nr(path, NR_ROW)
    plan = _plan_id(path, "2026-001")
    client = _client(path)
    assert client.get("/nr/99999").status_code == 404
    assert _post(client, "/nr/99999/ignore", {}).status_code == 404
    assert _post(client, f"/nr/{plan}/link", {"project_id": "99999"}).status_code == 404
    resp = _post(client, f"/nr/{plan}/link", {"project_id": "abc"})
    assert resp.status_code == 302 and resp.headers["Location"].endswith(f"/nr/{plan}")
    evil = _post(client, f"/nr/{plan}/ignore", {}, origin="http://evil.example")
    assert evil.status_code == 403


def _two_projects_in_one_department(path, ids):
    conn = connect(path)
    _dept(conn, ids["gym"], "체육진흥과", NOW)
    _dept(conn, ids["welfare"], "체육진흥과", NOW)
    conn.commit()
    conn.close()


CONTACT = {
    "head_name": "홍길동", "head_position": "과장", "head_tel": "063-000-0000",
    "staff_name": "김철수", "staff_position": "주무관", "staff_tel": "063-000-0001",
}  # fmt: skip


def _dept_form(client, pid, **extra):
    page = _text(client.get(f"/project/{pid}?edit=dept"))
    version = re.search(r'name="version" value="([^"]*)"', page).group(1)
    return {"exec_dept": "체육진흥과", "snippet": "", "version": version, **extra}


def test_the_department_form_saves_the_name_and_both_contacts_at_once(world):
    path, ids = world
    _two_projects_in_one_department(path, ids)
    client = _client(path)
    page = _text(client.get(f"/project/{ids['gym']}?edit=dept"))
    for field in CONTACT:
        assert f'name="{field}"' in page
    form = _dept_form(client, ids["gym"], **CONTACT)
    resp = _post(client, f"/project/{ids['gym']}/edit/dept", form)
    assert resp.status_code == 302
    assert "연락처" in _text(client.get(resp.headers["Location"]))
    other = _text(client.get(f"/project/{ids['welfare']}"))
    assert "홍길동" in other and "김철수" in other and "063-000-0001" in other
    gone = client.post(f"/project/{ids['gym']}/contact", data=CONTACT, headers=ORIGIN)
    assert gone.status_code == 404


def test_the_form_opens_with_the_current_contacts_and_marks_notice_values(world):
    path, ids = world
    _two_projects_in_one_department(path, ids)
    conn = connect(path)
    org = conn.execute("SELECT org_id FROM project WHERE id = ?", (ids["gym"],)).fetchone()[0]
    conn.execute(
        "INSERT INTO dept_contact (org_id, dept, staff_tel, auto_fields, updated_at) "
        "VALUES (?, '체육진흥과', '063-000-0001', 'staff_tel', ?)",
        (org, NOW),
    )
    conn.commit()
    conn.close()
    client = _client(path)
    shown = _text(client.get(f"/project/{ids['gym']}"))
    assert "063-000-0001" in shown and '<span class="auto">공고문</span>' in shown
    form = _text(client.get(f"/project/{ids['gym']}?edit=dept"))
    assert 'name="staff_tel" inputmode="tel" value="063-000-0001"' in form
    _post(client, f"/project/{ids['gym']}/edit/dept", _dept_form(client, ids["gym"], **CONTACT))
    assert '<span class="auto">공고문</span>' not in _text(client.get(f"/project/{ids['gym']}"))


def test_renaming_the_department_leaves_contacts_alone_and_says_so(world):
    """폼에는 옛 부서의 연락처가 들어 있다. 그대로 새 부서에 쓰면 새 부서 담당자를 덮는다."""
    path, ids = world
    _two_projects_in_one_department(path, ids)
    conn = connect(path)
    org = conn.execute("SELECT org_id FROM project WHERE id = ?", (ids["gym"],)).fetchone()[0]
    conn.execute(
        "INSERT INTO dept_contact (org_id, dept, head_name, updated_at) "
        "VALUES (?, '문화체육과', '이몽룡', ?)",
        (org, NOW),
    )
    conn.commit()
    conn.close()
    client = _client(path)
    form = _dept_form(client, ids["gym"], **CONTACT)
    resp = _post(client, f"/project/{ids['gym']}/edit/dept", {**form, "exec_dept": "문화체육과"})
    assert resp.status_code == 302
    assert "부서가 바뀌어 연락처는 저장하지 않았습니다" in _text(
        client.get(resp.headers["Location"])
    )
    conn = connect(path)
    rows = conn.execute("SELECT dept, head_name FROM dept_contact ORDER BY dept").fetchall()
    conn.close()
    assert [tuple(r) for r in rows] == [("문화체육과", "이몽룡")]


def test_the_department_form_opens_with_the_current_name_and_evidence(world):
    """번호 하나 고치려고 부서를 다시 적게 하면 근거 문장이 사라진다."""
    path, ids = world
    _two_projects_in_one_department(path, ids)
    conn = connect(path)
    conn.execute(
        "UPDATE dept_check SET snippet = '사업관련 문의: 체육진흥과' WHERE project_id = ?",
        (ids["gym"],),
    )
    conn.commit()
    conn.close()
    form = _text(_client(path).get(f"/project/{ids['gym']}?edit=dept"))
    assert 'name="exec_dept" value="체육진흥과"' in form
    assert "사업관련 문의: 체육진흥과</textarea>" in form


def test_a_locked_contact_save_leaves_no_half_saved_department(world, monkeypatch):
    path, ids = world
    _two_projects_in_one_department(path, ids)
    client = _client(path)

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(edit, "save_contact", locked)
    form = _dept_form(client, ids["gym"], **CONTACT)
    resp = _post(client, f"/project/{ids['gym']}/edit/dept", {**form, "snippet": "새 근거"})
    assert resp.status_code == 503
    conn = connect(path)
    saved = conn.execute("SELECT COUNT(*) FROM dept_check WHERE snippet = '새 근거'").fetchone()
    conn.close()
    assert saved[0] == 0  # 부서 저장이 먼저 커밋돼 반만 남으면 안 된다


def test_the_print_sheet_fills_head_position_and_direct_line(world):
    path, ids = world
    _two_projects_in_one_department(path, ids)
    client = _client(path)
    _post(client, f"/project/{ids['gym']}/edit/dept", _dept_form(client, ids["gym"], **CONTACT))
    sheet = _text(client.get("/print"))
    assert "<td>홍길동</td>" in sheet and "<td>과장</td>" in sheet
    assert "<td>063-000-0000</td>" in sheet


def test_a_bad_direct_line_keeps_the_other_fields_and_says_why(world):
    path, ids = world
    _two_projects_in_one_department(path, ids)
    client = _client(path)
    form = _dept_form(client, ids["gym"], **{**CONTACT, "staff_tel": "내선 12"})
    resp = _post(client, f"/project/{ids['gym']}/edit/dept", form)
    assert resp.status_code == 422
    text = _text(resp)
    assert "9~11자리" in text and 'value="내선 12"' in text and 'value="홍길동"' in text


def test_the_settings_page_lists_every_kind_with_current_values(world):
    path, _ = world
    text = _text(_client(path).get("/settings"))
    for label in (
        "제목 필수 키워드",
        "제목 제외 키워드",
        "기관 제외 키워드",
        "설치계획서 기관 별칭",
    ):
        assert label in text
    assert 'name="remove_title_excluded" value="감리"' in text
    assert 'href="/settings"' in text  # 상단 메뉴
    assert 'class="setting-search"' in text  # 115개짜리 제외 키워드 목록은 검색으로 거른다


def test_settings_preview_then_apply_hides_only_checked_candidates(world):
    path, ids = world
    client = _client(path)
    form = {"add_title_excluded": "다목적"}
    preview = _post(client, "/settings/preview", form)
    text = _text(preview)
    assert preview.status_code == 200
    assert "완주군 다목적체육관" in text  # 공고 '완주군 다목적체육관 건립 설계용역'
    assert f'name="hide" value="{ids["gym"]}">' in text  # 기본값 체크 안 함
    fp = re.search(r'name="fingerprint" value="([0-9a-f]+)"', text).group(1)
    resp = _post(
        client,
        "/settings/apply",
        {**form, "fingerprint": fp, "hide": [str(ids["gym"]), str(ids["museum"])]},
    )
    assert resp.status_code == 302
    c = sqlite3.connect(path)
    hidden = dict(c.execute("SELECT id, hidden_reason FROM project WHERE hidden_at IS NOT NULL"))
    c.close()
    assert hidden == {ids["gym"]: "설정 변경: 제외 키워드 '다목적'"}  # 후보 아닌 박물관은 그대로
    assert 'value="다목적"' in _text(client.get("/settings"))


def test_settings_apply_after_someone_else_saved_shows_the_preview_again(world):
    path, _ = world
    client = _client(path)
    form = {"add_org_excluded": "시험청"}
    fp = re.search(
        r'name="fingerprint" value="([0-9a-f]+)"', _text(_post(client, "/settings/preview", form))
    ).group(1)
    c = sqlite3.connect(path)
    c.execute(
        "INSERT INTO setting_item (kind, value, added_at) VALUES ('org_excluded', '먼저청', 'x')"
    )
    c.commit()
    c.close()
    resp = _post(client, "/settings/apply", {**form, "fingerprint": fp})
    assert resp.status_code == 409
    assert "그사이 설정이 바뀌었습니다. 다시 확인하세요" in _text(resp)


def test_a_bad_settings_line_is_shown_again_with_the_reason(world):
    path, _ = world
    resp = _post(_client(path), "/settings/preview", {"add_org_excluded": "감\n교육원"})
    assert resp.status_code == 422
    text = _text(resp)
    assert "키워드는 2자 이상이어야 합니다: 감" in text and "교육원" in text


def test_unchanged_settings_say_so(world):
    path, _ = world
    client = _client(path)
    resp = _post(client, "/settings/preview", {"add_title_excluded": "감리"})
    assert resp.status_code == 302
    assert "바뀐 것이 없습니다" in _text(client.get(resp.headers["Location"]))


def test_settings_writes_refuse_another_site(world):
    path, _ = world
    client = _client(path)
    for url in ("/settings/preview", "/settings/apply"):
        resp = _post(client, url, {"add_org_excluded": "시험청"}, origin="http://evil.example")
        assert resp.status_code == 403


def test_back_to_list_keeps_the_last_query(world):
    """상세를 보고 목록으로 돌아가면 걸어 둔 조회 조건이 그대로다 — 저장하고 돌아와도 같다."""
    path, ids = world
    client = _client(path)
    client.get("/?focus=1&sort=name&desc=0")
    page = _text(client.get(f"/project/{ids['gym']}"))
    assert 'href="/?focus=1&amp;sort=name&amp;desc=0">← 목록으로' in page
    client.get("/")  # 조건 지우기
    assert 'href="/">← 목록으로' in _text(client.get(f"/project/{ids['gym']}"))


def _launches(monkeypatch):
    from nara.web import launch

    seen = []
    monkeypatch.setattr(launch, "launch", lambda args, db_path: seen.append((args, db_path)))
    return seen


def _run_log(path, command, args="", started=None, finished=None):
    conn = connect(path)
    conn.execute(
        "INSERT INTO run_log (command, args, started_at, finished_at, status) "
        "VALUES (?, ?, ?, ?, ?)",
        (command, args, started or NOW, finished, "ok" if finished else None),
    )
    conn.commit()
    conn.close()


def test_the_list_page_starts_a_chosen_step_in_the_background(world, monkeypatch):
    """예약을 기다리지 않고 지금 조회한다. 진행현황(Claude 비용)은 고를 수 없다."""
    path, _ = world
    seen = _launches(monkeypatch)
    client = _client(path)
    page = _text(client.get("/"))
    assert 'name="step"' in page and "지금 실행" in page
    assert 'value="dept"' in page and 'value="status"' not in page
    resp = _post(client, "/run", {"step": "dept"})
    assert resp.status_code == 302
    assert seen == [(["run", "steps", "--step", "dept"], path)]
    assert "실행을 시작했습니다" in _text(client.get(resp.headers["Location"]))


def test_an_unknown_step_or_a_running_slot_starts_nothing(world, monkeypatch):
    from nara.slot import acquire

    path, _ = world
    seen = _launches(monkeypatch)
    client = _client(path)
    assert _post(client, "/run", {"step": "status"}).status_code == 400
    conn = connect(path)
    acquire(conn, datetime.now())
    conn.close()
    resp = _post(client, "/run", {"step": "collect"})
    assert resp.status_code == 302
    assert "예약 실행이 돌고 있어" in _text(client.get(resp.headers["Location"]))
    assert seen == []


def test_the_detail_page_refreshes_one_project(world, monkeypatch):
    path, ids = world
    seen = _launches(monkeypatch)
    client = _client(path)
    page = _text(client.get(f"/project/{ids['gym']}"))
    assert "이 사업 다시 조회" in page
    resp = _post(client, f"/project/{ids['gym']}/refresh", {})
    assert resp.status_code == 302
    assert seen == [(["run", "project", str(ids["gym"])], path)]
    _run_log(
        path, "run project", str(ids["gym"]), started=datetime.now().isoformat(timespec="seconds")
    )
    page = _text(client.get(f"/project/{ids['gym']}"))
    assert "다시 조회" in page and "실행 중" in page


def test_an_unfinished_recent_run_shows_as_running(world):
    path, _ = world
    now = datetime.now()
    _run_log(path, "collect", started=now.isoformat(timespec="seconds"))
    _run_log(path, "enrich award", started=(now - timedelta(hours=3)).isoformat(timespec="seconds"))
    page = _text(_client(path).get("/"))
    assert "수집 " in page and "실행 중" in page
    assert "끝나지 않음" in page  # 3시간 전에 시작해 아직 안 끝난 낙찰 조회는 죽은 실행이다


def test_manual_runs_refuse_another_site(world, monkeypatch):
    path, ids = world
    seen = _launches(monkeypatch)
    client = _client(path)
    assert (
        _post(client, "/run", {"step": "collect"}, origin="http://evil.example").status_code == 403
    )
    url = f"/project/{ids['gym']}/refresh"
    assert _post(client, url, {}, origin="http://evil.example").status_code == 403
    assert seen == []


def _set_winner(path, pid, winner, award_date=None):
    conn = connect(path)
    conn.execute(
        "UPDATE project SET winner = ?, award_date = ? WHERE id = ?", (winner, award_date, pid)
    )
    conn.commit()
    conn.close()


def test_a_winner_a_person_typed_beats_the_g2b_award_in_the_list_and_print(world):
    """나라장터가 다른 업체를 돌려줘도 사람이 적은 값이 보인다. 공고 없는 이관 사업도 채워진다."""
    path, ids = world
    _set_winner(path, ids["welfare"], "수동건축")
    _set_winner(path, ids["sheet_unknown"], "이관건축", "2026-05-01")
    rows = {r["id"]: r["winner"] for r in _list(path).rows}
    assert rows[ids["welfare"]] == "수동건축"
    assert rows[ids["sheet_unknown"]] == "이관건축"
    page = _text(_client(path).get("/print"))
    assert "수동건축" in page and "이관건축" in page and "가건축" not in page


def test_the_project_form_saves_the_winner_and_shows_it_in_the_project_table(world):
    path, ids = world
    client = _client(path)
    page = _text(client.get(f"/project/{ids['sheet_unknown']}?edit=info"))
    assert 'name="winner"' in page and 'name="award_date"' in page
    version = re.search(r'name="version" value="([^"]*)"', page).group(1)
    form = _info(winner="이관건축", award_date="2026-05-01", version=version)
    resp = _post(client, f"/project/{ids['sheet_unknown']}/edit/info", form)
    assert resp.status_code == 302
    page = _text(client.get(resp.headers["Location"]))
    assert "바꾼 칸: 낙찰업체·낙찰일" in page
    assert "<dt>낙찰업체</dt><dd>이관건축</dd>" in page


def test_picking_an_imported_candidate_fills_the_empty_head_fields(world):
    """이관 후보에는 부서장 이름·직위(근거 문장)와 직통번호가 있다. 고르면 빈 칸을 채운다."""
    path, ids = world
    conn = connect(path)
    conn.execute(
        "INSERT INTO dept_check (project_id, exec_dept, head_tel, snippet, decided_by, "
        "confirmed, checked_at) VALUES (?, '도시디자인과', '063-000-0002', '부서장 김성범 과장', "
        "'imported', 0, ?)",
        (ids["gym"], NOW),
    )
    conn.commit()
    conn.close()
    client = _client(path)
    page = _text(client.get(f"/project/{ids['gym']}?edit=dept"))
    assert "도시디자인과" in page and "부서장 김성범 과장" in page and "063-000-0002" in page
    pick = re.search(r'name="pick" value="(\d+)"', page).group(1)
    form = _dept_form(client, ids["gym"], exec_dept="", pick=pick, head_name="이몽룡")
    resp = _post(client, f"/project/{ids['gym']}/edit/dept", form)
    assert resp.status_code == 302
    conn = connect(path)
    row = conn.execute(
        "SELECT head_name, head_position, head_tel FROM dept_contact WHERE dept = '도시디자인과'"
    ).fetchone()
    conn.close()
    assert tuple(row) == ("이몽룡", "과장", "063-000-0002")  # 적은 이름이 이기고 빈 칸만 채운다


def test_picking_the_current_imported_department_fills_the_heads_without_clearing_the_field(world):
    """폼은 실행부서 칸을 지금 부서로 미리 채운다. 그 칸을 비우지 않고 후보를 골라 저장해도
    후보의 부서장이 채워져야 한다 — 실제 사용에서 칸을 비우는 사람은 없다(2026-10-22 보고)."""
    path, ids = world
    conn = connect(path)
    conn.execute(
        "INSERT INTO dept_check (project_id, exec_dept, head_tel, snippet, decided_by, "
        "confirmed, checked_at) VALUES (?, '도시디자인과', '063-000-0002', '부서장 김성범 과장', "
        "'imported', 1, ?)",
        (ids["gym"], NOW),
    )
    conn.commit()
    conn.close()
    client = _client(path)
    page = _text(client.get(f"/project/{ids['gym']}?edit=dept"))
    assert 'name="exec_dept" value="도시디자인과"' in page  # 미리 채워진 그대로 보낸다
    pick = re.search(r'name="pick" value="(\d+)"', page).group(1)
    form = _dept_form(
        client, ids["gym"], exec_dept="도시디자인과", snippet="부서장 김성범 과장", pick=pick
    )
    resp = _post(client, f"/project/{ids['gym']}/edit/dept", form)
    assert resp.status_code == 302
    conn = connect(path)
    row = conn.execute(
        "SELECT head_name, head_position, head_tel FROM dept_contact WHERE dept = '도시디자인과'"
    ).fetchone()
    conn.close()
    assert row is not None and tuple(row) == ("김성범", "과장", "063-000-0002")


def test_every_page_links_to_the_renewable_energy_centre_site(world):
    """설치계획서를 내고 확인하는 신재생에너지센터 로그인 화면으로 바로 간다. 새 탭으로 연다."""
    path, _ = world
    page = _text(_client(path).get("/"))
    link = re.search(r'<a href="https://nr\.energy\.or\.kr/C0/CST_C0/login\.do"[^>]*>', page)
    assert link is not None
    assert 'target="_blank"' in link.group(0) and 'rel="noopener noreferrer"' in link.group(0)
    assert "신재생에너지센터" in page


def test_stylesheets_and_fonts_open_without_login(world):
    """로그인 화면도 디자인 토큰·글꼴을 입어야 한다 — static은 PUBLIC_ENDPOINTS에 있다."""
    path, _ = world
    client = _app(path).test_client()
    for name in ("css/tokens.css", "css/nara.css", "fonts/Pretendard-Regular.woff2"):
        resp = client.get(f"/static/{name}")
        assert resp.status_code == 200, name
    tokens = _text(client.get("/static/css/tokens.css"))
    assert 'url("../fonts/Pretendard-Regular.woff2")' in tokens
