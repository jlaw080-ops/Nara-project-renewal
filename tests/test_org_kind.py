"""수요기관 성격 분류. 목록의 '기관 성격' 필터가 이 결과로 거른다."""

import json

import pytest

from nara.db import connect, migrate
from nara.org_kind import KIND_LABELS, classify, refresh_org_kinds


@pytest.mark.parametrize(
    ("name", "code", "kind"),
    [
        # 행정기관 코드 1·9로 시작 = 중앙행정기관과 그 소속
        ("산림청 동부지방산림청 강릉국유림관리소", "1400447", "national"),
        ("중앙선거관리위원회", "9760000", "national"),
        ("공군제8전투비행단", "ZD00185", "national"),
        # 3·4·5 = 기초, 6 = 광역과 그 사업소
        ("서울특별시 종로구", "3000000", "local"),
        ("경상북도 포항시 농업기술센터", "5020033", "local"),
        ("서울특별시 서울아리수본부", "6114419", "local"),
        # 교육은 이름이 코드보다 앞선다 — 시립·도립 대학도 교육기관이다
        ("서울특별시 서울시립대학교", "6110158", "education"),
        ("목포대학교", "7000392", "education"),
        ("고려대학교 세종캠퍼스", "C550000", "education"),
        ("경기도교육청", "", "education"),
        ("경기도 화성오산교육지원청", "", "education"),
        # 대학병원은 교육기관이 아니라 공공기관이다
        ("경상국립대학교병원", "B554581", "public"),
        ("분당서울대학교병원", "Z007981", "public"),
        ("한국환경공단", "B552584", "public"),
        ("국립공원공단 북한산국립공원사무소", "Z005204", "public"),
        ("한국전기연구원", "Z004847", "public"),
        ("한전KDN(주)", "Z004651", "public"),
        ("충남테크노파크", "Z001330", "public"),
        # 지자체가 세운 재단 = 출자·출연기관
        ("재단법인 남원시바이오산업연구원", "Z028654", "public"),
        ("재단법인 대구광역시 동구문화재단", "Z025831", "public"),
        ("(재)구미전자정보기술원", "Z009087", "public"),
        ("김해도시개발공사", "", "public"),
        # 민간 법인·단체는 기타 (사용자 결정 2026-12-14: 원불교·FITI는 기타)
        ("재단법인원불교", "Z016888", "other"),
        ("재단법인FITI시험연구원", "Z001800", "other"),
        ("충주산림조합", "Z004166", "other"),
        ("주식회사 포네이처스", "ZT05613", "other"),
        # 코드가 없으면 이름으로 지자체를 알아본다
        ("송파구", "", "local"),
        ("울산중구", "", "local"),
        ("전북특별자치도 고창군 보건소", "", "local"),
        ("창원시마산합포구", "", "local"),
    ],
)
def test_classify(name: str, code: str, kind: str) -> None:
    assert classify(name, code) == kind


def test_every_kind_has_label() -> None:
    assert set(KIND_LABELS) == {"national", "local", "education", "public", "other"}


def _org(conn, name: str) -> int:
    return conn.execute(
        "INSERT INTO org (name, added_at) VALUES (?, '2026-12-14')", (name,)
    ).lastrowid


def test_refresh_uses_notice_code_and_reclassifies(tmp_path) -> None:
    """공고가 나중에 들어와 코드가 생기면 다시 매긴다 — 이름만 보고 정한 값에 머물지 않는다."""
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    org_id = _org(conn, "어느 기관")
    refresh_org_kinds(conn)
    assert conn.execute("SELECT kind FROM org WHERE id = ?", (org_id,)).fetchone()[0] == "other"

    conn.execute(
        "INSERT INTO notice (bid_no, org_id, org_name, title, raw_json, collected_at) "
        "VALUES ('B1', ?, '어느 기관', '공고', ?, '2026-12-14')",
        (org_id, json.dumps({"dminsttCd": "1400000"})),
    )
    refresh_org_kinds(conn)
    assert conn.execute("SELECT kind FROM org WHERE id = ?", (org_id,)).fetchone()[0] == "national"


def test_migrate_fills_kind(tmp_path) -> None:
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    _org(conn, "경기도교육청")
    conn.commit()
    migrate(conn)
    assert conn.execute("SELECT kind FROM org").fetchone()[0] == "education"


def test_a_new_org_gets_a_kind_at_once(tmp_path) -> None:
    """설치계획서·시트 이관으로 새로 생긴 기관도 공고를 기다리지 않고 바로 필터에 걸린다."""
    from pathlib import Path

    from nara.config import load_settings
    from nara.store import upsert_org

    conn = connect(tmp_path / "t.db")
    migrate(conn)
    settings = load_settings(Path(__file__).resolve().parents[1] / "config.toml")
    org_id = upsert_org(conn, "경기도교육청", settings, "2026-12-14T09:00:00")
    assert conn.execute("SELECT kind FROM org WHERE id = ?", (org_id,)).fetchone()[0] == "education"
