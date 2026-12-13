"""수집 흐름 — API에서 받아 필터를 거쳐 DB에 넣는다."""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import httpx

from nara.config import Settings
from nara.filters import is_focus_org, is_local_government, org_passes, title_passes
from nara.g2b.list_api import NoticeItem, iter_notices
from nara.org_kind import refresh_org_kinds
from nara.runlog import RunCounters
from nara.store import ensure_project, promote_focus_orgs, upsert_notice, upsert_org

# 지자체 건축 설계도 나라장터가 일반용역으로 분류할 때가 있다(2026-10 울산 남구 도서관).
# 일반용역은 연구·전시·장비 설계가 대부분이라 지자체 공고만 받는다.
LOCAL_GOVERNMENT_SERVICE_DIV = "일반용역"


def _service_div_passes(item: NoticeItem, settings: Settings) -> bool:
    if item.service_div == settings.service_div_name:
        return True
    return item.service_div == LOCAL_GOVERNMENT_SERVICE_DIV and is_local_government(item.org_name)


def _accepts(item: NoticeItem, settings: Settings) -> bool:
    if not _service_div_passes(item, settings):
        return False
    if settings.skip_cancelled and "취소" in item.kind:
        return False
    if not item.bid_no:
        return False
    return title_passes(item.title, settings) and org_passes(item.org_name, settings)


def collect_range(
    conn: sqlite3.Connection,
    client: httpx.Client,
    api_key: str,
    settings: Settings,
    begin: datetime,
    end: datetime,
    counters: RunCounters,
    org: str | None = None,
) -> int:
    """기간 안의 공고를 수집한다. 새로 넣은 건수를 돌려준다.

    org를 주면 그 이름이 들어간 수요기관만 묻고, 그중 관심기관 공고만 넣는다
    (서울 소급 — 본부·사업소의 과거 공고까지 넣지 않는다).
    """
    now = datetime.now().isoformat(timespec="seconds")
    # 설정에 관심기관을 더했으면 이미 등록된 기관도 여기서 관심으로 올린다.
    promote_focus_orgs(conn, settings)
    added = 0
    for item in iter_notices(client, api_key, begin, end, org=org):
        counters.processed += 1
        if not _accepts(item, settings):
            continue
        if org and not is_focus_org(item.org_name, settings):
            continue
        org_id = upsert_org(conn, item.org_name, settings, now)
        # 이미 받은 공고면 원래 사업을 쓴다. 변경공고에서 공고명이 바뀌어도 바뀐 이름으로
        # 사업을 새로 만들면 공고 없는 빈 사업이 남는다.
        known = conn.execute(
            "SELECT project_id FROM notice WHERE bid_no = ?", (item.bid_no,)
        ).fetchone()
        if known:
            project_id = known["project_id"]
        else:
            project_id = ensure_project(conn, org_id, item.title, "g2b", now)
        if upsert_notice(conn, item, org_id, project_id, now):
            added += 1
            counters.updated += 1
    # 새로 들어온 기관도 이번 실행에서 바로 '기관 성격' 필터에 걸리게 한다.
    refresh_org_kinds(conn)
    conn.commit()
    return added


CURSOR_KEY = "backfill_cursor"


@dataclass(frozen=True)
class BackfillResult:
    added: int
    cursor: str
    done: bool


def _get_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def _set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO app_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


def backfill(
    conn: sqlite3.Connection,
    client: httpx.Client,
    api_key: str,
    settings: Settings,
    days_back: int,
    chunk_days: int,
    counters: RunCounters,
    now: datetime | None = None,
    max_chunks: int | None = None,
    org: str | None = None,
) -> BackfillResult:
    """과거 공고를 기간을 쪼개 과거에서 현재 방향으로 수집한다.

    org를 주면 그 기관만 소급하고, 이어하기 위치도 기관별로 따로 둔다.
    """
    # CLI는 min=1로 막지만 이 함수는 직접 부를 수 있다. chunk_days가 0 이하면
    # cursor가 전진하지 않아 while 루프가 끝나지 않는다.
    if chunk_days < 1:
        raise ValueError(f"chunk_days는 1 이상이어야 한다: {chunk_days}")
    if days_back < 1:
        raise ValueError(f"days_back은 1 이상이어야 한다: {days_back}")
    now = now or datetime.now()
    floor = (now - timedelta(days=days_back)).date()
    key = f"{CURSOR_KEY}:{org}" if org else CURSOR_KEY
    saved = _get_state(conn, key)
    cursor = date.fromisoformat(saved) if saved else floor
    cursor = max(cursor, floor)

    added = 0
    chunks = 0
    while cursor < now.date():
        if max_chunks is not None and chunks >= max_chunks:
            _set_state(conn, key, cursor.isoformat())
            return BackfillResult(added, cursor.isoformat(), done=False)
        chunk_end = min(cursor + timedelta(days=chunk_days), now.date())
        added += collect_range(
            conn,
            client,
            api_key,
            settings,
            datetime.combine(cursor, datetime.min.time()),
            datetime.combine(chunk_end, datetime.min.time()),
            counters,
            org=org,
        )
        cursor = chunk_end
        chunks += 1
        _set_state(conn, key, cursor.isoformat())

    conn.execute("DELETE FROM app_state WHERE key = ?", (key,))
    conn.commit()
    return BackfillResult(added, cursor.isoformat(), done=True)
