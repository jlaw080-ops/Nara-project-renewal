import contextlib
import itertools
import logging
import queue
import time
from datetime import datetime

import httpx
import pytest

from nara.db import connect, migrate
from nara.nr_bot import (
    APP_STATE_LAST_ROUND,
    APP_STATE_REST_UNTIL,
    InboxMessenger,
    NrBot,
    configure_logging,
    count_new_projects,
)
from nara.nr_org import add_org, start_attempt
from nara.nr_round import CrawlReport, Reply
from nara.telegram import Poll, TelegramClient, TelegramError, Update

NOW = datetime(2026, 12, 7, 10, 30, 0)  # 월요일
PHONE = "010-1234-5678"


class FakeTG:
    def __init__(self, polls=()):
        self.sent, self.deleted, self.offsets = [], [], []
        self.polls = list(polls)

    def send(self, text):
        self.sent.append(text)
        return len(self.sent)

    def delete(self, message_id):
        self.deleted.append(message_id)
        return True

    def get_updates(self, offset, timeout_s=30):
        self.offsets.append(offset)
        return self.polls.pop(0) if self.polls else Poll([], None)


class FakeSite:
    def __init__(self):
        self.requested, self.submitted = [], []

    def request_code(self, bizno, phone):
        self.requested.append(bizno)
        return "sent", "ok"

    def submit_code(self, code):
        self.submitted.append(code)
        return True

    def crawl(self, timeout_s, stop):
        return CrawlReport(sent=1, errors=0, assist=False, finished=True)

    def logout(self):
        pass


class Factory:
    def __init__(self):
        self.calls, self.site = 0, FakeSite()

    def __call__(self):
        self.calls += 1
        return contextlib.nullcontext(self.site)


def wait_for(cond, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("기다리던 조건이 되지 않았다")


@pytest.fixture
def setup(tmp_path):
    db = tmp_path / "t.db"
    conn = connect(db)
    migrate(conn)
    add_org(conn, "가기관", "1000000001")
    add_org(conn, "가나다대학교", "1000000002")
    tg, factory = FakeTG(), Factory()
    bot = NrBot(db, tg, PHONE, factory, now=lambda: NOW, sleep=lambda s: None)
    return bot, tg, factory, conn


def upd(text, n=1, message_id=50):
    return Update(n, message_id, text)


def state(conn, key):
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def prompts(tg):
    return [t for t in tg.sent if "6자리" in t]


def test_unknown_command_gets_help_text(setup):
    bot, tg, _, _ = setup
    bot.handle_update(upd("/start"))
    assert "/수집" in tg.sent[-1]


def test_list_and_status_replies_do_not_include_phone(setup):
    bot, tg, _, _ = setup
    bot.handle_update(upd("/목록"))
    bot.handle_update(upd("/상태"))
    assert "가기관" in tg.sent[0]
    assert all("1234" not in t and "010" not in t for t in tg.sent)


def test_collect_while_round_running_replies_in_progress_and_starts_no_second_site(setup):
    bot, tg, factory, _ = setup
    bot.handle_update(upd("/수집 가기관"))
    wait_for(lambda: prompts(tg))
    bot.handle_update(upd("/수집 가나다", 2))
    assert any("진행 중" in t for t in tg.sent)
    assert factory.calls == 1
    bot.handle_update(upd("건너뛰기", 3))
    bot.join(3)


def test_collect_with_unregistered_name_replies_not_registered_and_does_not_login(setup):
    bot, tg, factory, _ = setup
    bot.handle_update(upd("/수집 없는기관"))
    assert "등록되지 않은 기관" in tg.sent[-1] and factory.calls == 0


def test_collect_name_with_multiple_matches_lists_candidates(setup):
    bot, tg, factory, _ = setup
    bot.handle_update(upd("/수집 가"))
    assert "가기관" in tg.sent[-1] and "가나다대학교" in tg.sent[-1] and factory.calls == 0


def test_stop_command_ends_round_during_wait(setup):
    bot, tg, factory, _ = setup
    bot.handle_update(upd("/수집 가기관"))
    wait_for(lambda: prompts(tg))
    bot.handle_update(upd("/그만", 2))
    bot.join(3)
    assert any("중단" in t for t in tg.sent) and factory.site.submitted == []


def test_six_digit_text_outside_a_round_is_deleted_unused_and_explained(setup):
    bot, tg, factory, _ = setup
    bot.handle_update(upd("123456", message_id=9))
    assert tg.deleted == [9] and factory.calls == 0
    # 무엇이 안 됐는지 알려 주되, 인증번호를 다시 적지는 않는다
    assert len(tg.sent) == 1 and "123456" not in tg.sent[0] and "/수집" in tg.sent[0]


def test_plain_text_outside_a_round_tells_how_to_restart_and_starts_nothing(setup):
    # 건너뛴 뒤 "시작"·기관명만 보내면 아무 답이 없어 진행되는 줄 알고 기다리게 된다
    bot, tg, factory, _ = setup
    bot.handle_update(upd("안성시 다시"))
    assert factory.calls == 0 and tg.deleted == []
    assert "진행 중인 수집이 없습니다" in tg.sent[-1] and "/수집 <기관명>" in tg.sent[-1]


def test_regular_round_opens_once_per_day_and_records_last_round_before_asking(setup):
    bot, tg, factory, conn = setup
    bot.tick()
    assert state(conn, APP_STATE_LAST_ROUND) == "2026-12-07"
    wait_for(lambda: any("시작할까요" in t for t in tg.sent))
    bot.handle_update(upd("건너뛰기"))
    bot.join(3)
    sent_before = len(tg.sent)
    bot.tick()
    assert factory.calls <= 1 and len(tg.sent) == sent_before


def test_rest_command_sets_and_clears_rest_until(setup):
    bot, tg, factory, conn = setup
    bot.handle_update(upd("/쉬기 2026-12-08"))
    assert state(conn, APP_STATE_REST_UNTIL) == "2026-12-08"
    bot.tick()
    assert factory.calls == 0 and not any("시작할까요" in t for t in tg.sent)
    bot.handle_update(upd("/쉬기 해제"))
    assert state(conn, APP_STATE_REST_UNTIL) is None
    bot.handle_update(upd("/쉬기 내일"))
    assert "날짜" in tg.sent[-1]


def test_startup_closes_orphan_attempts_and_does_not_rerun_today(setup):
    bot, tg, factory, conn = setup
    org_id = conn.execute("SELECT id FROM nr_login_org LIMIT 1").fetchone()["id"]
    start_attempt(conn, org_id, NOW)
    conn.execute(
        "INSERT INTO app_state (key, value) VALUES (?, ?)", (APP_STATE_LAST_ROUND, "2026-12-07")
    )
    conn.commit()
    ticks = itertools.count()
    bot.run_forever(should_stop=lambda: next(ticks) >= 1)
    row = conn.execute("SELECT result, message FROM nr_login_attempt").fetchone()
    assert (row["result"], row["message"]) == ("error", "중단됨")
    assert factory.calls == 0 and tg.sent == []


def test_startup_discards_updates_that_arrived_while_offline(setup):
    bot, tg, factory, _ = setup
    tg.polls = [Poll([upd("/수집 가기관")], 5)]
    ticks = itertools.count()
    bot.tick = lambda: None
    bot.run_forever(should_stop=lambda: next(ticks) >= 1)
    assert factory.calls == 0 and tg.offsets[:2] == [None, 5]


def test_updates_from_other_chat_never_reach_handle_update(tmp_path):
    db = tmp_path / "t.db"
    conn = connect(db)
    migrate(conn)
    add_org(conn, "가기관", "1000000001")
    calls = itertools.count()

    def handler(request):
        n = next(calls)
        result = (
            []
            if n == 0
            else [
                {"update_id": 9, "message": {"message_id": 1, "chat": {"id": 999}, "text": "/수집"}}
            ]
        )
        return httpx.Response(200, json={"ok": True, "result": result})

    tg = TelegramClient("1:tok", 777, client=httpx.Client(transport=httpx.MockTransport(handler)))
    factory = Factory()
    bot = NrBot(db, tg, PHONE, factory, now=lambda: NOW, sleep=lambda s: None)
    bot.tick = lambda: None
    ticks = itertools.count()
    bot.run_forever(should_stop=lambda: next(ticks) >= 1)
    assert factory.calls == 0


def test_telegram_errors_do_not_stop_the_loop(setup):
    bot, tg, _, _ = setup
    waits = []
    bot._sleep = waits.append
    attempts = itertools.count()

    def flaky(offset, timeout_s=30):
        if next(attempts) == 1:
            raise TelegramError("getUpdates 연결 실패: ConnectError")
        return Poll([], None)

    tg.get_updates = flaky
    bot.tick = lambda: None
    ticks = itertools.count()
    bot.run_forever(should_stop=lambda: next(ticks) >= 2)
    assert waits == [5]


def test_summary_new_projects_counts_nr_plan_rows_new_since_round_start(setup):
    _, _, _, conn = setup
    for key, state_, at in [
        ("a", "new", "2026-12-07T10:31:00"),
        ("b", "new", "2026-12-07T09:00:00"),
        ("c", "auto", "2026-12-07T10:32:00"),
    ]:
        conn.execute(
            "INSERT INTO nr_plan (key, org_name, building_name, received_at, updated_at, "
            "match_state) VALUES (?, 'o', 'b', ?, ?, ?)",
            (key, at, at, state_),
        )
    conn.commit()
    assert count_new_projects(conn, NOW) == 1


def test_logging_setup_keeps_bot_token_out_of_logs(caplog):
    configure_logging()
    handler = lambda r: httpx.Response(200, json={"ok": True, "result": []})  # noqa: E731
    tg = TelegramClient(
        "1:SECRETTOKEN", 7, client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with caplog.at_level(logging.INFO):
        tg.get_updates(None, 0)
    assert "SECRETTOKEN" not in caplog.text


def test_failed_reply_does_not_reprocess_the_batch_and_later_updates_still_run(setup):
    bot, tg, _, _ = setup
    sends = itertools.count()
    original = tg.send

    def flaky(text):
        if next(sends) == 0:
            raise TelegramError("sendMessage 실패: HTTP 500")
        return original(text)

    tg.send = flaky
    tg.polls = [Poll([], None), Poll([upd("/상태", 7), upd("/목록", 8)], 9), Poll([], None)]
    bot.tick = lambda: None
    ticks = itertools.count()
    bot.run_forever(should_stop=lambda: next(ticks) >= 2)
    assert tg.offsets[1:] == [None, 9]
    assert any("가기관" in t for t in tg.sent)


def test_unexpected_error_in_tick_does_not_kill_the_loop(setup):
    bot, tg, _, _ = setup

    def boom():
        raise RuntimeError("database is locked")

    bot.tick = boom
    ticks = itertools.count()
    bot.run_forever(should_stop=lambda: next(ticks) >= 2)
    assert len(tg.offsets) >= 3


def test_old_command_is_ignored_with_notice(setup):
    bot, tg, factory, _ = setup
    old = Update(1, 1, "/수집 가기관", int(NOW.timestamp()) - 600)
    bot.handle_update(old)
    assert factory.calls == 0 and "오래된" in tg.sent[-1]


def test_fresh_command_is_processed(setup):
    bot, tg, factory, _ = setup
    bot.handle_update(Update(1, 1, "/수집 가기관", int(NOW.timestamp()) - 10))
    wait_for(lambda: prompts(tg))
    bot.handle_update(upd("건너뛰기", 3))
    bot.join(3)
    assert factory.calls == 1


def test_old_six_digit_text_is_deleted_not_used(setup):
    bot, tg, factory, _ = setup
    bot.handle_update(Update(1, 33, "123456", int(NOW.timestamp()) - 600))
    assert tg.deleted == [33] and factory.calls == 0


def test_round_is_recorded_in_run_log(setup):
    bot, tg, _, conn = setup
    bot.handle_update(upd("/수집 가기관"))
    wait_for(lambda: prompts(tg))
    bot.handle_update(upd("건너뛰기", 3))
    bot.join(3)
    row = conn.execute("SELECT command, processed, status FROM run_log").fetchone()
    assert row["command"] == "nr-bot round" and row["processed"] == 1


def test_inbox_messenger_flush_returns_pending_and_empties_the_queue():
    inbox = queue.Queue()
    inbox.put(Reply("a", 1))
    inbox.put(Reply("123456", 2))
    messenger = InboxMessenger(FakeTG(), inbox)
    assert [r.text for r in messenger.flush()] == ["a", "123456"]
    assert messenger.flush() == []


def test_leftover_six_digit_reply_is_deleted_when_the_round_ends(setup):
    bot, tg, _, _ = setup
    bot.handle_update(upd("/수집 가기관"))
    wait_for(lambda: prompts(tg))
    bot._inbox.put(Reply("건너뛰기", 3))
    bot._inbox.put(Reply("424242", 77))
    bot.join(3)
    assert 77 in tg.deleted
