"""신재생에너지센터에 위임받아 로그인하는 기관 목록과 회차 대상 선정."""

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

# 가입이 안 된 기관은 이 기간 동안 다시 고르지 않는다
NOT_MEMBER_RETRY_DAYS = 30
RESULTS = ("success", "not_member", "code_wrong", "no_reply", "skipped", "error")
# 사용자가 건너뛰었거나 응답이 없던 기관은 확인한 것으로 치지 않는다 — 다음 회차에도 앞에 선다
_NOT_COUNTED = ("skipped", "no_reply")


@dataclass(frozen=True)
class NrOrg:
    id: int
    name: str
    bizno: str
    enabled: bool
    note: str | None
    last_checked_at: str | None
    last_result: str | None


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _org(row: sqlite3.Row) -> NrOrg:
    return NrOrg(
        id=row["id"],
        name=row["name"],
        bizno=row["bizno"],
        enabled=bool(row["enabled"]),
        note=row["note"],
        last_checked_at=row["last_checked_at"],
        last_result=row["last_result"],
    )


def normalize_bizno(raw: str) -> str:
    digits = re.sub(r"[\s-]", "", raw)
    if not re.fullmatch(r"\d{10}", digits):
        raise ValueError(f"사업자등록번호는 숫자 10자리여야 한다: {raw!r}")
    return digits


def add_org(conn: sqlite3.Connection, name: str, bizno: str, note: str | None = None) -> NrOrg:
    number = normalize_bizno(bizno)
    try:
        conn.execute(
            "INSERT INTO nr_login_org (name, bizno, note) VALUES (?, ?, ?)", (name, number, note)
        )
    except sqlite3.IntegrityError:
        raise ValueError(f"이미 등록된 사업자등록번호다: {number}") from None
    conn.commit()
    return _org(conn.execute("SELECT * FROM nr_login_org WHERE bizno = ?", (number,)).fetchone())


def set_enabled(conn: sqlite3.Connection, bizno: str, enabled: bool) -> None:
    number = normalize_bizno(bizno)
    cursor = conn.execute(
        "UPDATE nr_login_org SET enabled = ? WHERE bizno = ?", (int(enabled), number)
    )
    if cursor.rowcount == 0:
        raise ValueError(f"등록되지 않은 사업자등록번호다: {number}")
    conn.commit()


def list_orgs(conn: sqlite3.Connection) -> list[NrOrg]:
    return [_org(r) for r in conn.execute("SELECT * FROM nr_login_org ORDER BY id")]


def find_orgs(conn: sqlite3.Connection, query: str) -> list[NrOrg]:
    """사용 중인 기관 가운데 이름에 query가 들어 있는 곳. 공백은 무시한다."""
    needle = re.sub(r"\s+", "", query)
    if not needle:
        return []
    named = [(re.sub(r"\s+", "", o.name), o) for o in list_orgs(conn) if o.enabled]
    # '서울특별시'는 구청 이름에도 들어 있다 — 똑같은 이름이 있으면 그곳만 고른다
    exact = [o for name, o in named if name == needle]
    return exact or [o for name, o in named if needle in name]


def pick_due(conn: sqlite3.Connection, now: datetime, limit: int) -> list[NrOrg]:
    """오래 확인하지 않은 순(한 번도 안 한 곳이 먼저)으로 사용 중인 기관을 고른다."""
    retry_after = _iso(now - timedelta(days=NOT_MEMBER_RETRY_DAYS))
    rows = conn.execute(
        "SELECT * FROM nr_login_org WHERE enabled = 1 "
        "AND (last_result IS NOT 'not_member' OR last_checked_at <= ?) "
        "ORDER BY last_checked_at IS NOT NULL, last_checked_at, id LIMIT ?",
        (retry_after, limit),
    )
    return [_org(r) for r in rows]


def start_attempt(conn: sqlite3.Connection, org_id: int, now: datetime) -> int:
    cursor = conn.execute(
        "INSERT INTO nr_login_attempt (org_id, started_at) VALUES (?, ?)", (org_id, _iso(now))
    )
    conn.commit()
    return cursor.lastrowid


def finish_attempt(
    conn: sqlite3.Connection,
    attempt_id: int,
    result: str,
    *,
    now: datetime,
    sent: int = 0,
    errors: int = 0,
    message: str | None = None,
) -> None:
    if result not in RESULTS:
        raise ValueError(f"알 수 없는 결과: {result!r}")
    conn.execute(
        "UPDATE nr_login_attempt SET finished_at = ?, result = ?, sent = ?, errors = ?, "
        "message = ? WHERE id = ?",
        (_iso(now), result, sent, errors, message, attempt_id),
    )
    org_id = conn.execute(
        "SELECT org_id FROM nr_login_attempt WHERE id = ?", (attempt_id,)
    ).fetchone()["org_id"]
    if result in _NOT_COUNTED:
        conn.execute("UPDATE nr_login_org SET last_result = ? WHERE id = ?", (result, org_id))
    else:
        conn.execute(
            "UPDATE nr_login_org SET last_result = ?, last_checked_at = ? WHERE id = ?",
            (result, _iso(now), org_id),
        )
    conn.commit()


def close_orphan_attempts(conn: sqlite3.Connection, now: datetime) -> int:
    """봇이 도중에 죽어 끝나지 않은 시도를 error로 닫는다."""
    cursor = conn.execute(
        "UPDATE nr_login_attempt SET finished_at = ?, result = 'error', message = '중단됨' "
        "WHERE finished_at IS NULL",
        (_iso(now),),
    )
    conn.commit()
    return cursor.rowcount
