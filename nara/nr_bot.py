"""텔레그램 봇 본체 — 지시를 듣고, 평일 10시에 정기 회차를 연다.

회차는 별도 스레드에서 돌고, 사용자의 답은 회차마다 새로 만드는 inbox 큐로 전달한다.
휴대폰 번호와 인증번호는 로그·알림에 쓰지 않는다. 메시지 본문도 로그에 남기지 않는다.
"""

import contextlib
import logging
import queue
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import date, datetime
from pathlib import Path
from typing import Protocol

from nara.db import connect
from nara.nr_commands import (
    parse_collect_arg,
    parse_command,
    parse_rest_arg,
)
from nara.nr_org import NrOrg, close_orphan_attempts, find_orgs, list_orgs, pick_due
from nara.nr_round import Reply, SiteSession, discard_stale, format_summary, run_round
from nara.nr_schedule import next_regular_at, regular_round_due
from nara.runlog import run_log
from nara.telegram import TelegramError, Update

log = logging.getLogger("nara.nr_bot")

APP_STATE_LAST_ROUND = "nr_last_round"
APP_STATE_REST_UNTIL = "nr_rest_until"
REGULAR_LIMIT = 5
POLL_TIMEOUT_S = 30
BACKOFF_START_S = 5
BACKOFF_MAX_S = 60
MAX_AGE_S = 300  # 이보다 오래된 지시·답은 쓰지 않는다 (늦게 전달된 메시지로 문자가 나가면 안 된다)

HELP_TEXT = (
    "지시 목록\n"
    "/수집 — 지금 5곳 수집\n"
    "/수집 <기관명 일부> — 그 기관만\n"
    "/수집 <숫자> — 오래된 순으로 그 수만큼(최대 10곳)\n"
    "/목록 — 등록 기관과 마지막 확인\n"
    "/상태 — 진행 상황과 다음 정기 수집\n"
    "/그만 — 진행 중인 수집 끝내기\n"
    "/쉬기 <날짜> — 그날까지 정기 수집 쉬기 (풀려면 /쉬기 해제)"
)
IDLE_TEXT = (
    "진행 중인 수집이 없습니다. 보낸 메시지는 쓰지 않았습니다.\n"
    "다시 하려면 /수집 <기관명> (예: /수집 안성), 지시 목록은 /도움말"
)


class Telegram(Protocol):
    def send(self, text: str) -> int: ...
    def delete(self, message_id: int) -> bool: ...
    def get_updates(self, offset: int | None, timeout_s: int = ...): ...


SiteFactory = Callable[[], AbstractContextManager[SiteSession]]


class InboxMessenger:
    """회차용 Messenger — 보내기·지우기는 텔레그램, 받기는 봇이 넣어 주는 큐에서."""

    def __init__(self, tg: Telegram, inbox: queue.Queue[Reply]):
        self._tg, self._inbox = tg, inbox

    def send(self, text: str) -> int:
        return self._tg.send(text)

    def wait_reply(self, timeout_s: float) -> Reply | None:
        try:
            return self._inbox.get(timeout=timeout_s)
        except queue.Empty:
            return None

    def delete(self, message_id: int) -> bool:
        return self._tg.delete(message_id)

    def flush(self) -> list[Reply]:
        pending: list[Reply] = []
        while True:
            try:
                pending.append(self._inbox.get_nowait())
            except queue.Empty:
                return pending


def configure_logging() -> None:
    """로그 설정. httpx는 INFO에 요청 주소를 남기는데 주소에 봇 토큰이 들어 있어 낮춘다."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def count_new_projects(conn: sqlite3.Connection, since: datetime) -> int:
    """회차가 시작된 뒤 나라 앱에 새 사업으로 들어온 설치계획 수."""
    row = conn.execute(
        "SELECT COUNT(*) FROM nr_plan WHERE match_state = 'new' AND received_at >= ?",
        (since.isoformat(timespec="seconds"),),
    ).fetchone()
    return row[0]


def _get_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _get_date(conn: sqlite3.Connection, key: str) -> date | None:
    value = _get_state(conn, key)
    return date.fromisoformat(value) if value else None


def _set_state(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None:
        conn.execute("DELETE FROM app_state WHERE key = ?", (key,))
    else:
        conn.execute(
            "INSERT INTO app_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
    conn.commit()


class NrBot:
    def __init__(
        self,
        db_path: Path,
        tg: Telegram,
        phone: str,
        site_factory: SiteFactory,
        now: Callable[[], datetime] = datetime.now,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._db_path, self._tg, self._phone = db_path, tg, phone
        self._site_factory, self._now, self._sleep = site_factory, now, sleep
        self._lock = threading.Lock()  # 잡혀 있으면 회차가 진행 중
        self._inbox: queue.Queue[Reply] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _conn(self):
        return contextlib.closing(connect(self._db_path))

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    # ---------- 지시 ----------
    def _is_old(self, update: Update) -> bool:
        return bool(update.date) and self._now().timestamp() - update.date > MAX_AGE_S

    def handle_update(self, update: Update) -> None:
        command = parse_command(update.text)
        if self._is_old(update):
            if command is not None:
                self._tg.send("오래된 지시라 무시했습니다. 다시 보내 주세요.")
            elif re.fullmatch(r"\d{6}", update.text.strip()):
                self._tg.delete(update.message_id)
            return
        if command is None:
            self._plain_text(update)
            return
        handlers = {
            "collect": self._collect,
            "list": self._list,
            "status": self._status,
            "stop": self._stop_round,
            "rest": self._rest,
        }
        handlers.get(command.name, self._help)(command.arg)

    def _plain_text(self, update: Update) -> None:
        inbox = self._inbox
        if self._lock.locked() and inbox is not None:
            inbox.put(Reply(update.text, update.message_id))
            return
        if re.fullmatch(r"\d{6}", update.text.strip()):
            self._tg.delete(update.message_id)  # 기다리는 회차가 없으면 인증번호로 쓰지 않는다
        self._tg.send(IDLE_TEXT)  # 답이 없으면 진행되는 줄 알고 기다리게 된다

    def _help(self, _arg: str | None = None) -> None:
        self._tg.send(HELP_TEXT)

    def _collect(self, arg: str | None) -> None:
        try:
            request = parse_collect_arg(arg, REGULAR_LIMIT)
        except ValueError as exc:
            self._tg.send(str(exc))
            return
        with self._conn() as conn:
            if request.query:
                found = find_orgs(conn, request.query)
                if not found:
                    self._tg.send(f"등록되지 않은 기관입니다: {request.query}")
                    return
                if len(found) > 1:
                    names = ", ".join(o.name for o in found)
                    self._tg.send(f"여러 곳이 맞습니다: {names}\n이름을 더 정확히 써 주세요.")
                    return
                orgs = found
            else:
                orgs = pick_due(conn, self._now(), request.count)
        if not orgs:
            self._tg.send("수집할 기관이 없습니다.")
            return
        self._start_round(orgs, confirm=False)

    def _list(self, _arg: str | None = None) -> None:
        with self._conn() as conn:
            orgs = list_orgs(conn)
        if not orgs:
            self._tg.send("등록된 기관이 없습니다.")
            return
        lines = []
        for org in orgs:
            when = org.last_checked_at[:10] if org.last_checked_at else "확인 전"
            tail = f"{when}, {org.last_result}" if org.last_result else when
            lines.append(f"- {org.name} ({tail}){'' if org.enabled else ' [사용 중지]'}")
        self._tg.send("\n".join(lines))

    def _status(self, _arg: str | None = None) -> None:
        with self._conn() as conn:
            last = _get_date(conn, APP_STATE_LAST_ROUND)
            rest = _get_date(conn, APP_STATE_REST_UNTIL)
        running = "진행 중" if self._lock.locked() else "없음"
        nxt = next_regular_at(self._now(), last, rest).strftime("%m-%d %H:%M")
        self._tg.send(f"진행 중인 수집: {running}\n다음 정기 수집: {nxt}")

    def _stop_round(self, _arg: str | None = None) -> None:
        inbox = self._inbox
        if not self._lock.locked() or inbox is None:
            self._tg.send("진행 중인 수집이 없습니다.")
            return
        self._stop.set()
        inbox.put(Reply("그만", 0))  # 답을 기다리는 중이어도 바로 깨운다
        self._tg.send("수집을 중단합니다.")

    def _rest(self, arg: str | None) -> None:
        try:
            until = parse_rest_arg(arg, self._now().date())
        except ValueError as exc:
            self._tg.send(str(exc))
            return
        with self._conn() as conn:
            if until == "clear":
                _set_state(conn, APP_STATE_REST_UNTIL, None)
                self._tg.send("정기 수집 쉬기를 풀었습니다.")
            else:
                _set_state(conn, APP_STATE_REST_UNTIL, until.isoformat())
                self._tg.send(f"{until.isoformat()}까지 정기 수집을 쉽니다.")

    # ---------- 회차 ----------
    def _start_round(self, orgs: list[NrOrg], *, confirm: bool) -> bool:
        if not self._lock.acquire(blocking=False):
            self._tg.send("이미 수집이 진행 중입니다.")
            return False
        self._stop = threading.Event()
        self._inbox = queue.Queue()
        self._thread = threading.Thread(
            target=self._round_main, args=(orgs, confirm, self._stop, self._inbox), daemon=True
        )
        self._thread.start()
        return True

    def _round_main(
        self, orgs: list[NrOrg], confirm: bool, stop: threading.Event, inbox: queue.Queue[Reply]
    ) -> None:
        messenger = InboxMessenger(self._tg, inbox)
        started = self._now()
        try:
            with self._conn() as conn:
                with run_log(conn, "nr-bot round", f"{len(orgs)}곳") as counters:
                    with self._site_factory() as site:
                        summary = run_round(
                            conn,
                            orgs,
                            phone=self._phone,
                            messenger=messenger,
                            site=site,
                            now=self._now,
                            stop=stop,
                            confirm_start=confirm,
                        )
                    counters.processed = summary.attempted
                    counters.updated = summary.success
                    counters.failed = summary.failed
                if summary.attempted:
                    self._tg.send(format_summary(summary, count_new_projects(conn, started)))
        except Exception as exc:  # 회차 하나의 실패가 봇을 죽이지 않게
            log.error("회차 실패: %s", type(exc).__name__)
            with contextlib.suppress(TelegramError):
                self._tg.send(f"수집 중 오류로 멈췄습니다: {type(exc).__name__}")
        finally:
            with contextlib.suppress(Exception):
                discard_stale(messenger)  # 회차가 끝난 뒤 남은 6자리 답은 대화방에서 지운다
            self._inbox = None
            self._lock.release()

    def tick(self) -> None:
        """정기 회차를 열 때가 됐으면 연다. 질문을 보내기 전에 오늘 날짜를 먼저 기록한다."""
        if self._lock.locked():
            return
        now = self._now()
        with self._conn() as conn:
            last = _get_date(conn, APP_STATE_LAST_ROUND)
            rest = _get_date(conn, APP_STATE_REST_UNTIL)
            if not regular_round_due(now, last, rest):
                return
            _set_state(conn, APP_STATE_LAST_ROUND, now.date().isoformat())
            orgs = pick_due(conn, now, REGULAR_LIMIT)
        if not orgs:
            self._tg.send("정기 수집: 대상 기관이 없습니다.")
            return
        self._start_round(orgs, confirm=True)

    # ---------- 상시 실행 ----------
    def run_forever(self, should_stop: Callable[[], bool] = lambda: False) -> None:
        with self._conn() as conn:
            closed = close_orphan_attempts(conn, self._now())
        if closed:
            log.warning("끝나지 않은 시도 %d건을 닫았습니다", closed)
        offset = self._drain()
        backoff = BACKOFF_START_S
        while not should_stop():
            self._safely("정기 회차", self.tick)
            try:
                poll = self._tg.get_updates(offset, POLL_TIMEOUT_S)
            except TelegramError as exc:
                log.warning("텔레그램 오류, %d초 뒤 다시: %s", backoff, exc)
                self._sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX_S)
                continue
            backoff = BACKOFF_START_S
            for update in poll.updates:
                # 처리하기 전에 넘긴다 — 처리에 실패해도 같은 지시를 다시 받지 않는다
                offset = update.update_id + 1
                self._safely("지시 처리", self.handle_update, update)
            if poll.next_offset is not None:
                offset = poll.next_offset

    @staticmethod
    def _safely(what: str, func: Callable, *args) -> None:
        """한 번의 실패가 봇을 죽이지 않게 한다. 로그에는 예외 이름만 남긴다."""
        try:
            func(*args)
        except Exception as exc:
            log.error("%s 실패: %s", what, type(exc).__name__)

    def _drain(self) -> int | None:
        """봇이 꺼진 동안 쌓인 메시지는 버린다 — 지난 지시나 인증번호로 문자가 나가면 안 된다."""
        backoff = BACKOFF_START_S
        while True:
            try:
                return self._tg.get_updates(None, 0).next_offset
            except TelegramError as exc:
                log.warning("텔레그램 오류, %d초 뒤 다시: %s", backoff, exc)
                self._sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX_S)
