from nara.nr_round import CrawlReport
from nara.nr_site import classify_request_outcome, drop_cached_worker, parse_crawl_state


def test_classify_sent():
    outcome, message = classify_request_outcome(
        ["인증번호가 전송되었습니다. 인증번호를 입력해 주세요."], False
    )
    assert outcome == "sent" and "전송" in message


def test_classify_not_member_when_signup_popup_opened():
    outcome, message = classify_request_outcome(["등록된 사용자가 아닙니다."], True)
    assert outcome == "not_member" and "등록된 사용자" in message


def test_classify_error_when_unknown_message_and_no_popup():
    assert classify_request_outcome(["잠시 후 다시 시도하세요."], False)[0] == "error"


def test_classify_error_when_no_dialog_at_all():
    outcome, message = classify_request_outcome([], False)
    assert outcome == "error" and message


def test_classify_sent_wins_even_if_popup_flag_is_set():
    assert classify_request_outcome(["인증번호가 전송되었습니다."], True)[0] == "sent"


def test_classify_masks_phone_digits_in_message():
    _, message = classify_request_outcome(["010-1234-5678 번호는 등록되지 않았습니다."], True)
    assert "1234" not in message and "5678" not in message


def test_parse_crawl_state_finished():
    state = {
        "running": False,
        "endedAt": "2026-12-07T10:00:00Z",
        "lastMessage": "모든 페이지를 처리했습니다.",
        "stats": {"nara": 7, "error": 1},
    }
    assert parse_crawl_state(state) == CrawlReport(sent=7, errors=1, assist=False, finished=True)


def test_parse_crawl_state_running():
    state = {"running": True, "stats": {"nara": 2}}
    assert parse_crawl_state(state) == CrawlReport(sent=2, errors=0, assist=False, finished=False)


def test_parse_crawl_state_assist_mode_flagged():
    state = {"running": True, "assist": True, "stats": {}}
    assert parse_crawl_state(state).assist is True


def test_parse_crawl_state_none_is_unfinished():
    assert parse_crawl_state(None) == CrawlReport(sent=0, errors=0, assist=False, finished=False)


def test_parse_crawl_state_stopped_on_failure_reports_problem():
    state = {
        "running": False,
        "endedAt": "2026-12-05T05:01:40Z",
        "lastMessage": "나라 앱 전송 실패: Failed to fetch — 설정 5번에서 연결 테스트를 해 보세요.",
        "lastError": "나라 앱 전송 실패: Failed to fetch",
        "stats": {"collected": 1, "error": 1},
    }
    report = parse_crawl_state(state)
    assert report.finished is False
    assert report.problem == "나라 앱 전송 실패: Failed to fetch"


def test_parse_crawl_state_counts_attachments():
    report = parse_crawl_state({"running": True, "stats": {"files": 3, "fileErrors": 1}})
    assert (report.files, report.file_errors) == (3, 1)


def test_cached_worker_is_dropped_and_extension_storage_kept(tmp_path):
    worker = tmp_path / "Default" / "Service Worker" / "ScriptCache"
    storage = tmp_path / "Default" / "Local Extension Settings"
    worker.mkdir(parents=True)
    storage.mkdir()
    (worker / "old").write_text("1.6.0")
    drop_cached_worker(tmp_path)
    assert not worker.parent.exists() and storage.exists()
    drop_cached_worker(tmp_path)  # 처음 켜는 프로필처럼 없어도 된다
