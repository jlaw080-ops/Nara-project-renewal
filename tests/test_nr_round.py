import threading
from datetime import datetime

import pytest

from nara.db import connect, migrate
from nara.nr_org import add_org, list_orgs
from nara.nr_round import CrawlReport, Reply, RoundSummary, format_summary, run_round

NOW = datetime(2026, 12, 7, 10, 0, 0)
PHONE = "010-1234-5678"
OK_CRAWL = CrawlReport(sent=4, errors=0, assist=False, finished=True)


class FakeMessenger:
    def __init__(self, events, replies, delete_ok=True, stale=()):
        self.events, self.replies, self.delete_ok = events, list(replies), delete_ok
        self.stale = list(stale)
        self.sent, self.deleted = [], []

    def send(self, text):
        self.sent.append(text)
        self.events.append(("send", text))
        return len(self.sent)

    def wait_reply(self, timeout_s):
        if self.stale:  # 지우지 않은 지난 답은 큐 앞에 있다
            item = self.stale.pop(0)
            self.events.append(("reply", item.text))
            return item
        assert self.replies, "시험이 준비한 답보다 더 많이 기다렸다"
        item = self.replies.pop(0)
        self.events.append(("reply", item))
        return None if item is None else Reply(item, 100 + len(self.events))

    def delete(self, message_id):
        self.deleted.append(message_id)
        return self.delete_ok

    def flush(self):
        stale, self.stale = self.stale, []
        self.events.append(("flush", len(stale)))
        return stale


class FakeSite:
    def __init__(self, events, outcomes=None, submit=True, crawl=OK_CRAWL, boom=()):
        self.events, self.outcomes, self.submit, self.crawl_report = (
            events,
            outcomes or {},
            submit,
            crawl,
        )
        self.boom = set(boom)
        self.requested, self.submitted, self.logouts = [], [], 0

    def request_code(self, bizno, phone):
        assert phone == PHONE
        self.events.append(("request", bizno))
        self.requested.append(bizno)
        if bizno in self.boom:
            raise RuntimeError("브라우저가 죽었다")
        return self.outcomes.get(bizno, ("sent", "인증번호가 전송되었습니다."))

    def submit_code(self, code):
        self.submitted.append(code)
        return self.submit

    def crawl(self, timeout_s, stop):
        self.events.append(("crawl", None))
        if callable(self.crawl_report):
            return self.crawl_report(stop)
        return self.crawl_report

    def logout(self):
        self.logouts += 1


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    migrate(c)
    return c


@pytest.fixture
def orgs(conn):
    return [add_org(conn, "가기관", "1000000001"), add_org(conn, "나기관", "1000000002")]


def run(conn, orgs, replies, *, confirm=False, site_kw=None, delete_ok=True, stop=None, stale=()):
    events = []
    messenger = FakeMessenger(events, replies, delete_ok, stale)
    site = FakeSite(events, **(site_kw or {}))
    summary = run_round(
        conn,
        orgs,
        phone=PHONE,
        messenger=messenger,
        site=site,
        now=lambda: NOW,
        stop=stop or threading.Event(),
        confirm_start=confirm,
    )
    return summary, messenger, site, events


def results(conn):
    return [r["result"] for r in conn.execute("SELECT result FROM nr_login_attempt ORDER BY id")]


def test_regular_round_sends_no_sms_until_user_says_start(conn, orgs):
    _, _, site, events = run(conn, orgs[:1], ["시작", "123456"], confirm=True)
    kinds = [e[0] for e in events]
    assert kinds.index("request") > events.index(("reply", "시작"))
    assert site.requested == ["1000000001"]


@pytest.mark.parametrize("replies", [["건너뛰기"], [None]])
def test_regular_round_cancelled_on_skip_or_silence(conn, orgs, replies):
    summary, _, site, _ = run(conn, orgs, replies, confirm=True)
    assert site.requested == [] and results(conn) == []
    assert summary.attempted == 0 and summary.stopped is True


def test_manual_round_requests_code_without_confirmation(conn, orgs):
    _, _, _, events = run(conn, orgs[:1], ["123456"], confirm=False)
    assert [e for e in events if e[0] != "flush"][0][0] == "request"


def test_not_member_org_is_recorded_and_next_org_continues_without_code_prompt(conn, orgs):
    outcomes = {"1000000001": ("not_member", "가입 안 됨")}
    summary, messenger, site, _ = run(conn, orgs, ["123456"], site_kw={"outcomes": outcomes})
    assert results(conn) == ["not_member", "success"]
    assert site.requested == ["1000000001", "1000000002"]
    assert summary.not_member == 1 and summary.success == 1
    first_prompts = [t for t in messenger.sent if "6자리" in t]
    assert len(first_prompts) == 1 and "나기관" in first_prompts[0]


def test_six_digit_reply_is_deleted_and_submitted(conn, orgs):
    _, messenger, site, _ = run(conn, orgs[:1], ["123456"])
    assert site.submitted == ["123456"]
    assert len(messenger.deleted) == 1


def test_non_six_digit_reply_is_not_submitted_and_user_is_reminded(conn, orgs):
    _, messenger, site, _ = run(conn, orgs[:1], ["123456 감사", "123456"])
    assert site.submitted == ["123456"]
    assert any("숫자 6자리만" in t for t in messenger.sent)
    assert site.requested == ["1000000001"]


def test_delete_failure_notifies_but_round_continues(conn, orgs):
    summary, messenger, site, _ = run(conn, orgs[:1], ["123456"], delete_ok=False)
    assert any("지우지 못했" in t for t in messenger.sent)
    assert site.submitted == ["123456"] and summary.success == 1


def test_no_reply_in_five_minutes_skips_org_and_ends_round_when_user_silent(conn, orgs):
    summary, messenger, site, _ = run(conn, orgs, [None, None])
    assert results(conn) == ["no_reply"]
    assert any("계속할까요" in t for t in messenger.sent)
    assert site.requested == ["1000000001"] and summary.stopped is True


def test_no_reply_then_user_continues_goes_to_next_org(conn, orgs):
    summary, _, site, _ = run(conn, orgs, [None, "시작", "123456"])
    assert results(conn) == ["no_reply", "success"]
    assert site.requested == ["1000000001", "1000000002"]
    assert summary.skipped == 1


def test_skip_reply_marks_skipped_and_keeps_last_checked(conn, orgs):
    run(conn, orgs[:1], ["건너뛰기"])
    assert results(conn) == ["skipped"]
    assert list_orgs(conn)[0].last_checked_at is None


def test_wrong_code_records_code_wrong_and_does_not_request_again(conn, orgs):
    summary, _, site, _ = run(conn, orgs[:1], ["123456"], site_kw={"submit": False})
    assert results(conn) == ["code_wrong"]
    assert site.requested == ["1000000001"] and summary.failed == 1


def test_stop_event_ends_round_after_current_org_and_logs_out(conn, orgs):
    def crawl(stop):
        stop.set()
        return CrawlReport(sent=2, errors=0, assist=False, finished=False)

    summary, _, site, _ = run(conn, orgs, ["123456"], site_kw={"crawl": crawl})
    assert site.requested == ["1000000001"] and site.logouts == 1
    assert summary.stopped is True and summary.sent == 2


def test_logout_called_for_every_attempted_org_even_on_error(conn, orgs):
    summary, _, site, _ = run(conn, orgs, ["123456"], site_kw={"boom": {"1000000001"}})
    assert results(conn) == ["error", "success"]
    assert site.logouts == 2 and summary.failed == 1


def test_assist_mode_records_error_and_ends_round(conn, orgs):
    report = CrawlReport(sent=0, errors=0, assist=True, finished=False)
    summary, _, site, _ = run(conn, orgs, ["123456"], site_kw={"crawl": report})
    assert results(conn) == ["error"]
    assert site.requested == ["1000000001"] and summary.stopped is True


def test_crawl_timeout_is_recorded_as_error(conn, orgs):
    report = CrawlReport(sent=1, errors=0, assist=False, finished=False)
    run(conn, orgs[:1], ["123456"], site_kw={"crawl": report})
    assert results(conn) == ["error"]


def test_summary_text_has_counts_and_no_phone_number(conn, orgs):
    summary, messenger, _, _ = run(conn, orgs, ["123456", "123456"])
    text = format_summary(summary, new_projects=2)
    assert "나라 앱 전송 8건" in text and "새 사업 2건" in text
    for body in [*messenger.sent, text]:
        assert "01012345678" not in body.replace("-", "") and "1234" not in body


def test_format_summary_marks_stopped():
    summary = RoundSummary(1, 0, 0, 0, 1, 0, 0, True)
    assert "중단" in format_summary(summary, 0)


def test_stale_replies_are_dropped_before_the_sms_request_and_six_digit_ones_deleted(conn, orgs):
    stale = [Reply("건너뛰기", 11), Reply("999999", 12)]
    _, messenger, site, events = run(conn, orgs[:1], ["123456"], stale=stale)
    assert site.submitted == ["123456"]
    assert 12 in messenger.deleted and 11 not in messenger.deleted
    kinds = [e[0] for e in events]
    assert kinds.index("flush") < kinds.index("request")


def test_stale_replies_are_dropped_before_the_start_question(conn, orgs):
    stale = [Reply("시작", 21)]
    summary, _, site, _ = run(conn, orgs, ["건너뛰기"], confirm=True, stale=stale)
    assert site.requested == [] and summary.stopped is True


def test_crawl_problem_records_error_with_reason_and_ends_round(conn, orgs):
    report = CrawlReport(
        sent=0, errors=1, assist=False, finished=False, problem="나라 앱 전송 실패"
    )
    summary, messenger, site, _ = run(conn, orgs, ["123456"], site_kw={"crawl": report})
    row = conn.execute("SELECT result, message FROM nr_login_attempt").fetchone()
    assert (row["result"], row["message"]) == ("error", "나라 앱 전송 실패")
    assert site.requested == ["1000000001"] and summary.stopped is True
    assert any("나라 앱 전송 실패" in t for t in messenger.sent)


def test_format_summary_reports_attachments_only_when_there_are_any():
    assert "첨부" not in format_summary(RoundSummary(attempted=1), 0)
    text = format_summary(RoundSummary(attempted=1, files=3, file_errors=1), 0)
    assert "첨부파일 3개" in text and "1개 실패" in text
