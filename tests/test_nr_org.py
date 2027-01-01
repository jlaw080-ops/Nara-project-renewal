from datetime import datetime, timedelta

import pytest

from nara.db import connect, migrate
from nara.nr_org import (
    NOT_MEMBER_RETRY_DAYS,
    add_org,
    close_orphan_attempts,
    find_orgs,
    finish_attempt,
    list_orgs,
    normalize_bizno,
    pick_due,
    set_enabled,
    start_attempt,
)

NOW = datetime(2026, 12, 7, 10, 0, 0)


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    migrate(c)
    return c


def _checked(conn, bizno, when, result="success"):
    conn.execute(
        "UPDATE nr_login_org SET last_checked_at = ?, last_result = ? WHERE bizno = ?",
        (when.isoformat(timespec="seconds"), result, bizno),
    )
    conn.commit()


def test_normalize_bizno_accepts_hyphens():
    assert normalize_bizno("112-82-03209") == "1128203209"


@pytest.mark.parametrize("raw", ["112-82-0320", "11282032091", "abc-82-03209", ""])
def test_normalize_bizno_rejects_bad_values(raw):
    with pytest.raises(ValueError):
        normalize_bizno(raw)


def test_add_org_rejects_duplicate_bizno(conn):
    add_org(conn, "가기관", "112-82-03209")
    with pytest.raises(ValueError):
        add_org(conn, "다른이름", "1128203209")


def test_pick_due_orders_never_checked_first_then_oldest(conn):
    add_org(conn, "A", "1000000001")
    add_org(conn, "B", "1000000002")
    add_org(conn, "C", "1000000003")
    _checked(conn, "1000000001", NOW - timedelta(days=1))
    _checked(conn, "1000000002", NOW - timedelta(days=9))
    assert [o.name for o in pick_due(conn, NOW, 5)] == ["C", "B", "A"]


def test_pick_due_skips_disabled(conn):
    add_org(conn, "A", "1000000001")
    add_org(conn, "B", "1000000002")
    set_enabled(conn, "1000000001", False)
    assert [o.name for o in pick_due(conn, NOW, 5)] == ["B"]


def test_pick_due_skips_not_member_within_30_days_but_not_after(conn):
    add_org(conn, "A", "1000000001")
    _checked(conn, "1000000001", NOW - timedelta(days=NOT_MEMBER_RETRY_DAYS - 1), "not_member")
    assert pick_due(conn, NOW, 5) == []
    _checked(conn, "1000000001", NOW - timedelta(days=NOT_MEMBER_RETRY_DAYS + 1), "not_member")
    assert [o.name for o in pick_due(conn, NOW, 5)] == ["A"]


def test_pick_due_respects_limit(conn):
    for i in range(1, 8):
        add_org(conn, f"O{i}", f"100000000{i}")
    assert len(pick_due(conn, NOW, 5)) == 5


@pytest.mark.parametrize("result", ["success", "not_member", "code_wrong", "error"])
def test_finish_attempt_updates_last_checked_for_counted_results(conn, result):
    org = add_org(conn, "A", "1000000001")
    attempt = start_attempt(conn, org.id, NOW)
    finish_attempt(conn, attempt, result, now=NOW, sent=3, errors=1, message="m")
    got = list_orgs(conn)[0]
    assert got.last_result == result
    assert got.last_checked_at == NOW.isoformat(timespec="seconds")


@pytest.mark.parametrize("result", ["skipped", "no_reply"])
def test_finish_attempt_keeps_last_checked_for_skipped_and_no_reply(conn, result):
    org = add_org(conn, "A", "1000000001")
    old = NOW - timedelta(days=3)
    _checked(conn, "1000000001", old)
    attempt = start_attempt(conn, org.id, NOW)
    finish_attempt(conn, attempt, result, now=NOW)
    got = list_orgs(conn)[0]
    assert got.last_result == result
    assert got.last_checked_at == old.isoformat(timespec="seconds")


def test_find_orgs_ignores_spaces_and_disabled(conn):
    add_org(conn, "강원 대학교", "1000000001")
    add_org(conn, "강원도청", "1000000002")
    set_enabled(conn, "1000000002", False)
    assert [o.name for o in find_orgs(conn, "강원대")] == ["강원 대학교"]
    assert find_orgs(conn, "강원도청") == []


def test_set_enabled_unknown_bizno_raises(conn):
    with pytest.raises(ValueError):
        set_enabled(conn, "1000000009", False)


def test_close_orphan_attempts_marks_error_interrupted(conn):
    org = add_org(conn, "A", "1000000001")
    start_attempt(conn, org.id, NOW)
    assert close_orphan_attempts(conn, NOW) == 1
    row = conn.execute("SELECT result, message, finished_at FROM nr_login_attempt").fetchone()
    assert (row["result"], row["message"]) == ("error", "중단됨")
    assert row["finished_at"] is not None
    assert close_orphan_attempts(conn, NOW) == 0


def test_find_orgs_prefers_the_exact_name(conn):
    add_org(conn, "서울특별시", "1000000001")
    add_org(conn, "서울특별시 강남구", "1000000002")
    assert [o.name for o in find_orgs(conn, "서울 특별시")] == ["서울특별시"]
    assert len(find_orgs(conn, "서울특별")) == 2
