"""회차 진행 — 기관마다 인증번호를 받아 로그인하고 수집한다.

메신저(텔레그램)와 사이트(브라우저)는 인터페이스로만 안다. 그래서 가짜로 시험할 수 있다.
휴대폰 번호와 인증번호는 알림 문구와 기록에 쓰지 않는다.
"""

import re
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from nara.nr_org import NrOrg, finish_attempt, start_attempt

START_WAIT_S = 1800
CODE_WAIT_S = 300
CRAWL_MAX_S = 3600  # 첨부까지 받으면 계획서가 많은 기관은 30분을 넘을 수 있다

CodeOutcome = Literal["sent", "not_member", "error"]


@dataclass(frozen=True)
class Reply:
    text: str
    message_id: int


@dataclass(frozen=True)
class CrawlReport:
    sent: int
    errors: int
    assist: bool  # 확장이 직접 클릭 모드로 바뀜 — 자동 실행으로는 진행할 수 없다
    finished: bool
    files: int = 0  # 나라 앱으로 보낸 첨부파일
    file_errors: int = 0
    problem: str | None = None  # 확장이 오류로 멈춘 이유 (예: 나라 앱 전송 실패)


class Messenger(Protocol):
    def send(self, text: str) -> int: ...
    def wait_reply(self, timeout_s: float) -> Reply | None: ...
    def delete(self, message_id: int) -> bool: ...
    def flush(self) -> list[Reply]: ...


class SiteSession(Protocol):
    def request_code(self, bizno: str, phone: str) -> tuple[CodeOutcome, str]: ...
    def submit_code(self, code: str) -> bool: ...
    def crawl(self, timeout_s: float, stop: threading.Event) -> CrawlReport: ...
    def logout(self) -> None: ...


@dataclass
class RoundSummary:
    attempted: int = 0
    success: int = 0
    not_member: int = 0
    failed: int = 0
    skipped: int = 0
    sent: int = 0
    errors: int = 0
    stopped: bool = False
    files: int = 0
    file_errors: int = 0


def format_summary(summary: RoundSummary, new_projects: int) -> str:
    head = "수집 중단" if summary.stopped else "수집 완료"
    files = f"\n첨부파일 {summary.files}개 받음" if summary.files or summary.file_errors else ""
    if summary.file_errors:
        files += f", {summary.file_errors}개 실패(다음 수집 때 다시 받음)"
    return (
        f"{head}: 기관 {summary.attempted}곳 — 성공 {summary.success}, "
        f"가입 안 됨 {summary.not_member}, 실패 {summary.failed}, 건너뜀 {summary.skipped}\n"
        f"나라 앱 전송 {summary.sent}건(새 사업 {new_projects}건), 오류 {summary.errors}건{files}"
    )


def discard_stale(messenger: Messenger) -> None:
    """지난 질문에 대한 늦은 답을 버린다. 6자리 숫자는 인증번호일 수 있으니 대화방에서도 지운다."""
    for reply in messenger.flush():
        if re.fullmatch(r"\d{6}", reply.text.strip()):
            messenger.delete(reply.message_id)


def _confirm_start(messenger: Messenger, orgs: list[NrOrg]) -> bool:
    discard_stale(messenger)
    names = ", ".join(o.name for o in orgs[:5]) + (" 외" if len(orgs) > 5 else "")
    messenger.send(
        f"설치계획서 수집: 오늘 대상 {len(orgs)}곳 ({names}). 시작할까요? (시작 / 건너뛰기)"
    )
    while True:
        reply = messenger.wait_reply(START_WAIT_S)
        if reply is None:
            messenger.send("답이 없어 이번 회차를 취소합니다.")
            return False
        answer = reply.text.strip()
        if answer == "시작":
            return True
        if answer in ("건너뛰기", "그만"):
            messenger.send("이번 회차를 취소합니다.")
            return False
        messenger.send("시작 또는 건너뛰기로 답해 주세요.")


def _ask_code(messenger: Messenger, org: NrOrg, stop: threading.Event) -> str:
    """사용자의 답을 돌려준다: 인증번호 6자리, 또는 결과 이름('skipped'·'no_reply')."""
    messenger.send(f"{org.name} 인증번호 6자리를 보내 주세요. (건너뛰기 / 그만)")
    while True:
        reply = messenger.wait_reply(CODE_WAIT_S)
        if reply is None:
            return "no_reply"
        text = reply.text.strip()
        if text == "건너뛰기":
            return "skipped"
        if text == "그만":
            stop.set()
            return "skipped"
        if re.fullmatch(r"\d{6}", text):
            if not messenger.delete(reply.message_id):
                messenger.send("인증번호 메시지를 지우지 못했습니다. 직접 지워 주세요.")
            return text
        messenger.send("인증번호는 숫자 6자리만 보내 주세요. (건너뛰기 / 그만)")


def run_round(
    conn: sqlite3.Connection,
    orgs: list[NrOrg],
    *,
    phone: str,
    messenger: Messenger,
    site: SiteSession,
    now: Callable[[], datetime],
    stop: threading.Event,
    confirm_start: bool,
) -> RoundSummary:
    summary = RoundSummary()
    if confirm_start and not _confirm_start(messenger, orgs):
        summary.stopped = True
        return summary
    for org in orgs:
        if stop.is_set():
            summary.stopped = True
            break
        summary.attempted += 1
        attempt = start_attempt(conn, org.id, now())
        try:
            keep_going = _one_org(conn, attempt, org, phone, messenger, site, now, stop, summary)
        except Exception as exc:  # 한 기관의 오류가 회차 전체를 막지 않게
            finish_attempt(conn, attempt, "error", now=now(), message=type(exc).__name__)
            summary.failed += 1
            messenger.send(f"{org.name}: 오류가 나서 건너뜁니다.")
            keep_going = True
        finally:
            _safe_logout(site)
        if not keep_going:
            summary.stopped = True
            break
    if stop.is_set():
        summary.stopped = True
    return summary


def _safe_logout(site: SiteSession) -> None:
    try:
        site.logout()
    except Exception:  # noqa: S110 — 로그아웃 실패가 다음 기관을 막지 않게
        pass


def _one_org(conn, attempt, org, phone, messenger, site, now, stop, summary) -> bool:
    """한 기관을 처리하고 회차를 계속할지 돌려준다."""
    discard_stale(messenger)  # 인증 문자를 요청하기 전의 답만 버린다 — 요청 뒤 온 인증번호는 살린다
    outcome, site_message = site.request_code(org.bizno, phone)
    if outcome == "not_member":
        finish_attempt(conn, attempt, "not_member", now=now(), message=site_message)
        summary.not_member += 1
        messenger.send(f"{org.name}: 가입되어 있지 않아 건너뜁니다.")
        return True
    if outcome == "error":
        finish_attempt(conn, attempt, "error", now=now(), message=site_message)
        summary.failed += 1
        messenger.send(f"{org.name}: 인증번호를 요청하지 못했습니다. ({site_message})")
        return True

    answer = _ask_code(messenger, org, stop)
    if answer == "no_reply":
        finish_attempt(conn, attempt, "no_reply", now=now())
        summary.skipped += 1
        discard_stale(messenger)
        messenger.send(f"{org.name}: 답이 없어 건너뜁니다. 계속할까요? (시작 / 그만)")
        follow = messenger.wait_reply(CODE_WAIT_S)
        return follow is not None and follow.text.strip() == "시작"
    if answer == "skipped":
        finish_attempt(conn, attempt, "skipped", now=now())
        summary.skipped += 1
        return not stop.is_set()

    if not site.submit_code(answer):
        finish_attempt(conn, attempt, "code_wrong", now=now())
        summary.failed += 1
        messenger.send(f"{org.name}: 인증번호가 맞지 않습니다. 다시 요청하지 않고 넘어갑니다.")
        return True

    report = site.crawl(CRAWL_MAX_S, stop)
    summary.sent += report.sent
    summary.errors += report.errors
    summary.files += report.files
    summary.file_errors += report.file_errors
    if report.assist:
        finish_attempt(
            conn,
            attempt,
            "error",
            now=now(),
            sent=report.sent,
            errors=report.errors,
            message="직접 클릭 모드로 바뀌어 멈춤",
        )
        summary.failed += 1
        messenger.send(f"{org.name}: 팝업이 자동으로 열리지 않아 회차를 멈춥니다.")
        return False
    if report.problem:
        finish_attempt(
            conn,
            attempt,
            "error",
            now=now(),
            sent=report.sent,
            errors=report.errors,
            message=report.problem,
        )
        summary.failed += 1
        messenger.send(f"{org.name}: 수집이 멈췄습니다 — {report.problem}. 회차를 멈춥니다.")
        return False
    if stop.is_set():
        finish_attempt(
            conn,
            attempt,
            "skipped",
            now=now(),
            sent=report.sent,
            errors=report.errors,
            message="사용자가 중단",
        )
        summary.skipped += 1
        return False
    if not report.finished:
        finish_attempt(
            conn,
            attempt,
            "error",
            now=now(),
            sent=report.sent,
            errors=report.errors,
            message="시간 안에 끝나지 않음",
        )
        summary.failed += 1
        messenger.send(f"{org.name}: 수집이 시간 안에 끝나지 않았습니다.")
        return True
    finish_attempt(conn, attempt, "success", now=now(), sent=report.sent, errors=report.errors)
    summary.success += 1
    return True
