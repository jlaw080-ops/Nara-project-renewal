# 신재생에너지센터 반자동 수집 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 맥에서 상시 실행되는 텔레그램 봇이 위임받은 기관 계정으로 신재생에너지센터에 차례로 로그인한다. 인증번호는 사용자가 텔레그램으로 회신하고, 수집은 기존 크롬 확장이 한다.

**Architecture:** `nara nr-bot`이 텔레그램을 long polling으로 듣고, 평일 10시 또는 `/수집` 지시에 회차를 연다. 회차 로직(`nr_round`)은 메신저와 사이트를 인터페이스(Protocol)로만 알아서 가짜로 시험한다. 실제 사이트 조작은 Playwright(Chromium + 기존 확장) 어댑터(`nr_site`) 한 곳에 모은다.

**Tech Stack:** Python 3.14, typer, httpx(텔레그램 API), sqlite3, Playwright(Chromium), pytest, launchd.

**Spec:** `docs/superpowers/specs/2026-12-01-nr-semi-auto-login-design.md`

## Global Constraints

- 사용자에게 보이는 모든 문구는 한국어. 코드 식별자는 영어, 주석은 한국어(기존 코드 관례).
- Python `>=3.14`, ruff `line-length = 100`, 규칙 `E,F,I,UP,B`. 저장소 커밋 형식은 `feat(nr): ...`처럼 한국어 설명.
- 비밀값(`NARA_NR_PHONE`, `NARA_TELEGRAM_TOKEN`, `NARA_TELEGRAM_CHAT`)은 `.env`에만 둔다. 저장소·로그·텔레그램 알림 본문·예외 메시지에 휴대폰 번호와 봇 토큰을 쓰지 않는다.
- 인증번호(6자리)는 메모리에서만 쓰고 기록하지 않는다. 받은 즉시 텔레그램 메시지를 지운다. 지우지 못하면 알림만 하고 수집은 계속한다.
- 대상은 `nr_login_org`에 등록되고 `enabled=1`인 기관뿐이다. 가입 안 된 기관은 진행하지 않고 기록한 뒤 다음으로 넘어간다.
- 정기 회차는 평일 10시, 회차당 5곳(오래 확인하지 않은 순). 수동 `/수집 <숫자>`는 최대 10곳.
- 대기 시간: 시작 확인 30분(1800초), 인증번호 회신 5분(300초), 기관당 수집 최대 30분(1800초).
- 인증 문자는 정기 회차에서는 사용자가 "시작"을 답한 뒤에만, 수동 지시 회차에서는 지시를 받은 뒤에만 요청한다.
- 등록되지 않은 대화방의 메시지는 무시한다.
- 기관 추가·사용 중지는 명령어(`nara nr-org`)로만 한다. 텔레그램으로는 바꾸지 않는다.
- 이 저장소는 공개다. 개인 경로와 비밀값을 파일에 넣지 않는다.
- `main`에 직접 커밋하지 않는다. 브랜치(예: `feat/nr-bot`)에서 작업한다. 커밋 끝줄: `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`.

## Review Focus

- 등록되지 않은 대화방이 6자리 숫자를 보내도 인증번호로 쓰이지 않고 답장도 받지 않는다. (Task 4, Task 8)
- 인증번호 자리에 `123456 감사`처럼 숫자 6자리가 아닌 답이 오면 사이트에 보내지 않고 다시 안내한다. (Task 6)
- 회차가 진행 중일 때 `/수집`이 또 오면 두 번째 브라우저를 띄우지 않고 "진행 중"이라고 답한다. (Task 8)
- 봇이 회차 도중 죽었다가 다시 켜지면, 끝나지 않은 시도를 `error`("중단됨")로 닫고 같은 날 정기 회차를 다시 열지 않는다. (Task 3, Task 8)
- 텔레그램 API 오류 메시지·로그 어디에도 봇 토큰(요청 URL에 들어 있다)과 휴대폰 번호가 나오지 않는다. (Task 4, Task 6)

---

### Task 1: 스파이크 — 한 기관으로 사이트 동작 확인 (버려도 되는 시험)

사용자와 함께 한다(인증번호를 직접 입력). 설계서 8절의 미확인 항목을 확인하고, 결과로 이 계획이 맞는지 판단한다.

**Files:**
- Create (커밋하지 않음): `data/nr-spike.py`
- Modify: `docs/superpowers/specs/2026-12-01-nr-semi-auto-login-design.md` 8절에 결과 표 추가
- Modify: `pyproject.toml` (`playwright` 의존성)

**Interfaces:**
- Produces: 아래 확인 결과. 이후 Task 7이 이 값을 쓴다 — 로그인 직후 주소, 신청서 목록까지 가는 클릭 순서, 수집 시작 버튼 선택자(`[data-act="start"]`가 맞는지), 확장 상태를 읽는 방법, 인증번호 유효 시간.

- [ ] **Step 1: 의존성과 브라우저 설치** — `uv add playwright`, `uv run playwright install chromium`. Python 3.14에서 설치·실행이 되는지 확인한다. 안 되면 여기서 멈추고 사용자에게 알린다.
- [ ] **Step 2: 스파이크 스크립트 작성** — `data/nr-spike.py`는 `launch_persistent_context`로 `data/nr-profile`을 쓰고 확장 폴더를 `--disable-extensions-except`/`--load-extension`으로 불러 화면 표시 모드로 로그인 페이지를 연다. 사업자번호·휴대폰을 넣고 "인증번호 받기"를 누른 뒤 터미널 `input()`으로 6자리를 받아 입력·제출한다. `dialog` 이벤트 메시지를 출력한다.
- [ ] **Step 3: 사용자가 터미널에서 실행** — 등록된 기관 하나로 실행하고, 로그인 후 확장의 "크롤링 시작"을 직접 눌러 팝업이 자동으로 열리는지 본다(직접 클릭 모드로 바뀌면 안 됨).
- [ ] **Step 4: 아래를 기록** — ① 로그인 직후 주소와 목록까지 필요한 클릭 ② 팝업 자동 열림 여부 ③ 서비스 워커에서 `chrome.storage.local.get('crawlState')`를 읽을 수 있는지 ④ 사이트 로그아웃 링크와 쿠키 삭제 후 재접속 시 로그인 화면이 나오는지 ⑤ 인증번호가 몇 분 뒤 만료되는지(가능하면) ⑥ 확장의 나라 앱 주소·토큰을 `chrome.storage`에 프로그램으로 넣을 수 있는지.
- [ ] **Step 5: 판단** — ②가 "열리지 않음"이면 중단하고 사용자와 설계를 다시 정한다. 그 밖이면 결과 표를 설계서 8절에 적고 커밋한다.

```bash
git add pyproject.toml uv.lock docs/superpowers/specs/2026-12-01-nr-semi-auto-login-design.md docs/superpowers/plans/2026-12-05-nr-semi-auto-login.md
git commit -m "docs(nr): 반자동 수집 설계·계획과 스파이크 결과"
```

### Task 2: 설정값과 DB 표

**Files:**
- Modify: `nara/config.py` (`Secrets`에 칸 추가, `load_secrets`), `nara/schema.sql`, `.env.example`
- Test: `tests/test_config.py`, `tests/test_db.py`

**Interfaces:**
- Produces: `Secrets.nr_phone: str | None`, `Secrets.telegram_token: str | None`, `Secrets.telegram_chat: int | None`(숫자가 아니면 `None`), `Secrets.nr_extension_dir: str | None`. `.env` 키는 `NARA_NR_PHONE`, `NARA_TELEGRAM_TOKEN`, `NARA_TELEGRAM_CHAT`, `NARA_NR_EXTENSION_DIR`.
- Produces: 표 `nr_login_org(id, name, bizno UNIQUE, enabled DEFAULT 1, note, last_checked_at, last_result)`, `nr_login_attempt(id, org_id → nr_login_org, started_at, finished_at, result, sent DEFAULT 0, errors DEFAULT 0, message)`. 둘 다 `CREATE TABLE IF NOT EXISTS`.

- [ ] **Step 1: 실패하는 시험** — `test_load_secrets_reads_nr_bot_keys`(네 키를 읽음), `test_telegram_chat_non_numeric_is_none`, `test_migrate_creates_nr_login_tables`(두 표가 있고 `migrate`를 두 번 불러도 같음).
- [ ] **Step 2: 실행해 실패 확인** — `uv run pytest tests/test_config.py tests/test_db.py -k "nr_ or telegram"` → FAIL.
- [ ] **Step 3: 구현** — 위 Interfaces대로 `config.py`·`schema.sql`을 고치고 `.env.example`에 네 키를 빈 값으로 추가한다.
- [ ] **Step 4: 통과 확인** — 같은 명령 → PASS.
- [ ] **Step 5: 커밋** — `feat(nr): 봇 설정값과 기관·시도 표`

### Task 3: 기관 목록과 선정 (`nara/nr_org.py`)

**Files:**
- Create: `nara/nr_org.py`
- Test: `tests/test_nr_org.py`

**Interfaces:**
- Consumes: Task 2의 두 표.
- Produces:
  - `@dataclass(frozen=True) class NrOrg: id: int; name: str; bizno: str; enabled: bool; note: str | None; last_checked_at: str | None; last_result: str | None`
  - `NOT_MEMBER_RETRY_DAYS = 30`
  - `normalize_bizno(raw: str) -> str` — 숫자만 남겨 10자리면 돌려주고 아니면 `ValueError`
  - `add_org(conn, name: str, bizno: str, note: str | None = None) -> NrOrg` — 중복이면 `ValueError`
  - `set_enabled(conn, bizno: str, enabled: bool) -> None` — 없으면 `ValueError`
  - `list_orgs(conn) -> list[NrOrg]`
  - `find_orgs(conn, query: str) -> list[NrOrg]` — 사용 중인 기관만, 공백 무시 부분 일치
  - `pick_due(conn, now: datetime, limit: int) -> list[NrOrg]`
  - `start_attempt(conn, org_id: int, now: datetime) -> int`
  - `finish_attempt(conn, attempt_id: int, result: str, *, now: datetime, sent: int = 0, errors: int = 0, message: str | None = None) -> None`
  - `close_orphan_attempts(conn, now: datetime) -> int` — 끝나지 않은 시도를 `error`, 메시지 `중단됨`으로 닫고 건수를 돌려준다
  - 결과값: `success | not_member | code_wrong | no_reply | skipped | error`

- [ ] **Step 1: 실패하는 시험**
  - `test_normalize_bizno_accepts_hyphens`: `"112-82-03209"` → `"1128203209"`; 9자리·글자 섞임 → `ValueError`
  - `test_add_org_rejects_duplicate_bizno`
  - `test_pick_due_orders_never_checked_first_then_oldest`
  - `test_pick_due_skips_disabled`
  - `test_pick_due_skips_not_member_within_30_days_but_not_after`
  - `test_pick_due_respects_limit`
  - `test_finish_attempt_updates_last_checked_for_success_not_member_code_wrong_error`
  - `test_finish_attempt_keeps_last_checked_for_skipped_and_no_reply`: 두 결과는 `last_result`만 바꾸고 `last_checked_at`은 그대로 → 다음 회차에도 앞쪽에 선다
  - `test_find_orgs_ignores_spaces_and_disabled`
  - `test_close_orphan_attempts_marks_error_interrupted`
- [ ] **Step 2: 실행해 실패 확인** — `uv run pytest tests/test_nr_org.py` → FAIL(모듈 없음).
- [ ] **Step 3: 구현** — 위 시그니처대로. `pick_due`의 정렬은 `last_checked_at IS NOT NULL, last_checked_at, id`.
- [ ] **Step 4: 통과 확인** → PASS.
- [ ] **Step 5: 커밋** — `feat(nr): 위임 기관 목록과 회차 대상 선정`

### Task 4: 텔레그램 클라이언트 (`nara/telegram.py`)

**Files:**
- Create: `nara/telegram.py`
- Test: `tests/test_telegram.py` (`httpx.MockTransport` 사용)

**Interfaces:**
- Produces:
  - `class TelegramError(Exception)` — 메시지에 요청 주소(토큰 포함)를 넣지 않는다
  - `@dataclass(frozen=True) class Update: update_id: int; message_id: int; text: str`
  - `@dataclass(frozen=True) class Poll: updates: list[Update]; next_offset: int | None`
  - `class TelegramClient: __init__(self, token: str, chat_id: int, *, client: httpx.Client | None = None)`; `get_updates(self, offset: int | None, timeout_s: int = 30) -> Poll`; `send(self, text: str) -> int`(message_id); `delete(self, message_id: int) -> bool`

- [ ] **Step 1: 실패하는 시험**
  - `test_get_updates_returns_only_registered_chat_text_messages`: 등록 대화방 2건, 다른 대화방 1건, 사진 1건 → 등록 대화방의 글자 메시지 2건만
  - `test_get_updates_next_offset_advances_past_dropped_updates`: 마지막 `update_id + 1`
  - `test_send_returns_message_id`
  - `test_delete_returns_false_when_api_says_not_ok`
  - `test_errors_never_contain_token`: 500 응답과 연결 오류 모두 `str(exc)`에 토큰이 없다
- [ ] **Step 2: 실행해 실패 확인** — FAIL.
- [ ] **Step 3: 구현** — 주소는 `https://api.telegram.org/bot<token>/<method>`. 응답 `ok`가 아니거나 HTTP 오류면 `TelegramError(f"{method} 실패: HTTP {status}")`. `httpx` 예외는 `from None`으로 이어받지 않는다. `get_updates`의 HTTP 제한 시간은 `timeout_s + 10`.
- [ ] **Step 4: 통과 확인** → PASS.
- [ ] **Step 5: 커밋** — `feat(nr): 텔레그램 클라이언트`

### Task 5: 지시 해석과 정기 회차 시각 (`nara/nr_commands.py`, `nara/nr_schedule.py`)

**Files:**
- Create: `nara/nr_commands.py`, `nara/nr_schedule.py`
- Test: `tests/test_nr_commands.py`, `tests/test_nr_schedule.py`

**Interfaces:**
- Produces (`nr_commands`):
  - `@dataclass(frozen=True) class Command: name: str; arg: str | None` — `name`은 `collect | list | status | stop | rest | help | unknown`
  - `parse_command(text: str) -> Command | None` — `/`로 시작하지 않으면 `None`. `/수집 /목록 /상태 /그만 /쉬기 /도움말`을 인식하고 나머지는 `unknown`
  - `@dataclass(frozen=True) class CollectRequest: count: int; query: str | None`
  - `parse_collect_arg(arg: str | None, regular_limit: int = 5, manual_max: int = 10) -> CollectRequest` — 없으면 5곳, 숫자면 `min(n, 10)`(1 미만이면 `ValueError`), 그 밖은 기관명 검색(`count`=10)
  - `parse_rest_arg(arg: str | None, today: date) -> date | Literal["clear"]` — `YYYY-MM-DD` 또는 `MM-DD`(오늘 이전이면 내년), `해제`는 `"clear"`, 그 밖은 `ValueError`
- Produces (`nr_schedule`):
  - `REGULAR_HOUR = 10`
  - `regular_round_due(now: datetime, last_round_on: date | None, rest_until: date | None) -> bool`
  - `next_regular_at(now: datetime, last_round_on: date | None, rest_until: date | None) -> datetime`

- [ ] **Step 1: 실패하는 시험**
  - `test_parse_command_returns_none_for_plain_text`; `test_parse_command_splits_name_and_arg`(`"/수집 강원대"` → `Command("collect","강원대")`)
  - `test_collect_arg_defaults_to_five`, `test_collect_arg_number_capped_at_ten`, `test_collect_arg_text_is_query`, `test_collect_arg_zero_raises`
  - `test_rest_arg_formats_and_clear`, `test_rest_arg_garbage_raises`
  - `test_due_on_weekday_after_ten`; `test_not_due_before_ten`; `test_not_due_on_weekend`; `test_not_due_if_already_ran_today`; `test_not_due_through_rest_until_inclusive_but_due_next_day`
  - `test_due_when_mac_was_off_at_ten_and_wakes_at_noon`
  - `test_next_regular_at_skips_weekend_and_rest`
- [ ] **Step 2: 실행해 실패 확인** — FAIL.
- [ ] **Step 3: 구현** — 위 시그니처대로. `regular_round_due`는 `now.hour >= 10` 조건이라 늦게 켜져도 그날 한 번 열린다.
- [ ] **Step 4: 통과 확인** → PASS.
- [ ] **Step 5: 커밋** — `feat(nr): 지시 해석과 정기 회차 시각`

### Task 6: 회차 진행 (`nara/nr_round.py`)

**Files:**
- Create: `nara/nr_round.py`
- Test: `tests/test_nr_round.py` (가짜 메신저·가짜 사이트)

**Interfaces:**
- Consumes: Task 3의 `NrOrg`와 `start_attempt/finish_attempt`.
- Produces:
  - `START_WAIT_S = 1800`, `CODE_WAIT_S = 300`, `CRAWL_MAX_S = 1800`
  - `@dataclass(frozen=True) class Reply: text: str; message_id: int`
  - `class Messenger(Protocol)`: `send(self, text: str) -> int`; `wait_reply(self, timeout_s: float) -> Reply | None`; `delete(self, message_id: int) -> bool`
  - `@dataclass(frozen=True) class CrawlReport: sent: int; errors: int; assist: bool; finished: bool`
  - `class SiteSession(Protocol)`: `request_code(self, bizno: str, phone: str) -> tuple[Literal["sent","not_member","error"], str]`; `submit_code(self, code: str) -> bool`; `crawl(self, timeout_s: float, stop: threading.Event) -> CrawlReport`; `logout(self) -> None`
  - `@dataclass class RoundSummary: attempted: int; success: int; not_member: int; failed: int; skipped: int; sent: int; errors: int; stopped: bool`
  - `run_round(conn, orgs: list[NrOrg], *, phone: str, messenger: Messenger, site: SiteSession, now: Callable[[], datetime], stop: threading.Event, confirm_start: bool) -> RoundSummary`
  - `format_summary(summary: RoundSummary, new_projects: int) -> str`

- [ ] **Step 1: 실패하는 시험** (가짜가 호출 순서를 기록한다)
  - `test_regular_round_sends_no_sms_until_user_says_start`: 확인 단계 전에는 `request_code` 호출 0회
  - `test_regular_round_cancelled_on_skip_or_30_minute_silence`: 호출 0회, 기록 없음
  - `test_manual_round_requests_code_without_confirmation`: `confirm_start=False`
  - `test_not_member_org_is_recorded_and_next_org_continues_without_code_prompt`: 메신저에 인증번호 요청 문구가 나가지 않는다
  - `test_six_digit_reply_is_deleted_and_submitted`: `delete`가 호출되고 `submit_code`가 그 6자리로 불린다
  - `test_non_six_digit_reply_is_not_submitted_and_user_is_reminded`: `"123456 감사"` → `submit_code` 0회, 안내 1회, 같은 기관 계속 대기
  - `test_delete_failure_notifies_but_round_continues`
  - `test_no_reply_in_five_minutes_skips_org_and_asks_to_continue`: `no_reply` 기록, "계속할까요?" 무응답이면 회차 종료
  - `test_skip_reply_marks_skipped`
  - `test_wrong_code_records_code_wrong_and_does_not_request_again`: `request_code` 기관당 1회
  - `test_stop_event_ends_round_after_current_org_and_logs_out`
  - `test_logout_called_for_every_attempted_org_even_on_error`
  - `test_summary_text_has_counts_and_no_phone_number`: 요약·모든 전송 문구에 `phone` 값이 없다
- [ ] **Step 2: 실행해 실패 확인** — FAIL.
- [ ] **Step 3: 구현** — 흐름은 설계서 4절 그대로. 기관마다 `start_attempt`→결과별 `finish_attempt`. 6자리 판별은 `re.fullmatch(r"\d{6}", text.strip())`. 인증번호 외 응답 중 `건너뛰기`는 `skipped`, `그만`은 `stop` 설정. 예외가 나면 그 기관을 `error`로 닫고 `logout`을 부른다.
- [ ] **Step 4: 통과 확인** → PASS.
- [ ] **Step 5: 커밋** — `feat(nr): 회차 진행 로직`

### Task 7: 사이트 어댑터 (`nara/nr_site.py`)

**Files:**
- Create: `nara/nr_site.py`
- Test: `tests/test_nr_site.py` (판별 함수만. 브라우저 동작은 Step 5의 수동 확인)

**Interfaces:**
- Consumes: Task 6의 `SiteSession`, `CrawlReport`; Task 1의 확인 결과(주소·클릭 순서·상태 읽기).
- Produces:
  - `classify_request_outcome(dialogs: list[str], signup_popup_opened: bool) -> tuple[Literal["sent","not_member","error"], str]` — 알림에 `전송되었습니다`가 있으면 `sent`, 회원가입 창이 열렸으면 `not_member`, 그 밖은 `error`. 두 번째 값은 사이트 안내문(휴대폰 번호는 `***`로 가려서)
  - `parse_crawl_state(state: dict | None) -> CrawlReport` — 확장의 `crawlState`(`running`, `assist`, `stats.nara`, `stats.error`)를 읽는다. `running`이 아니고 `endedAt`이 있으면 `finished=True`
  - `class PlaywrightSite: __init__(self, extension_dir: Path, profile_dir: Path, nara_url: str, nara_token: str)`; 컨텍스트 매니저(`__enter__`/`__exit__`로 브라우저 시작·종료); `SiteSession`의 네 메서드

- [ ] **Step 1: 실패하는 시험**
  - `test_classify_sent`, `test_classify_not_member_when_signup_popup_opened`, `test_classify_error_when_unknown_message_and_no_popup`
  - `test_classify_masks_phone_digits_in_message`
  - `test_parse_crawl_state_finished`, `test_parse_crawl_state_running`, `test_parse_crawl_state_assist_mode_flagged`, `test_parse_crawl_state_none_is_unfinished`
- [ ] **Step 2: 실행해 실패 확인** — FAIL.
- [ ] **Step 3: 구현(판별 함수)** — 위 규칙대로.
- [ ] **Step 4: 구현(`PlaywrightSite`)** — `launch_persistent_context(..., headless=False, args=[확장 불러오기 두 옵션])`. 시작할 때 서비스 워커에서 확장의 `naraUrl`(sync)·`naraToken`(local)을 넣는다. `dialog` 이벤트는 메시지를 모아 두고 수락한다. `crawl`은 확장 패널의 시작 버튼을 눌러 `crawlState`를 5초마다 읽고, 끝나거나 `timeout_s`가 지나거나 `stop`이 서면 멈춤 버튼을 누르고 돌아온다. 직접 클릭 모드(`assist`)가 보이면 즉시 멈춘다. `logout`은 사이트 로그아웃(Task 1 결과)을 누른 뒤 쿠키를 지운다.
- [ ] **Step 5: 수동 확인** — 사용자가 터미널에서 짧은 스크립트로 기관 하나를 돌려 인증번호 요청→입력→수집→로그아웃이 한 번에 되는지 확인한다. 안 되면 Task 1의 기록과 비교해 고친다.
- [ ] **Step 6: 커밋** — `feat(nr): Playwright 사이트 어댑터`

### Task 8: 봇 본체 (`nara/nr_bot.py`)

**Files:**
- Create: `nara/nr_bot.py`
- Test: `tests/test_nr_bot.py` (가짜 텔레그램 클라이언트·가짜 사이트 팩토리)

**Interfaces:**
- Consumes: Task 3·4·5·6·7 전부, `nara.db.connect/migrate`, `nara.slot`의 `app_state` 사용 방식.
- Produces:
  - `APP_STATE_LAST_ROUND = "nr_last_round"`, `APP_STATE_REST_UNTIL = "nr_rest_until"` (`app_state` 키, 값은 `YYYY-MM-DD`)
  - `class InboxMessenger` — `Messenger` 구현. `send/delete`는 `TelegramClient`로, `wait_reply`는 봇이 넣어 주는 `queue.Queue[Reply]`에서 읽는다
  - `class NrBot: __init__(self, db_path: Path, tg: TelegramClient, phone: str, site_factory: Callable[[], ContextManager[SiteSession]], now: Callable[[], datetime] = datetime.now)`; `handle_update(self, update: Update) -> None`; `tick(self) -> None`(정기 회차 시각 확인); `run_forever(self) -> None`

- [ ] **Step 1: 실패하는 시험**
  - `test_unknown_command_gets_help_text`
  - `test_list_and_status_replies_do_not_include_phone`
  - `test_collect_while_round_running_replies_in_progress_and_starts_no_second_site`
  - `test_collect_with_unregistered_name_replies_not_registered_and_does_not_login`
  - `test_collect_name_with_multiple_matches_lists_candidates`
  - `test_stop_command_sets_stop_event_during_round`
  - `test_six_digit_text_outside_a_round_is_ignored_and_deleted`: 대기 중인 회차가 없을 때 숫자 6자리는 사이트로 가지 않는다
  - `test_regular_round_opens_once_per_day_and_records_last_round_before_asking`: 시작 질문을 보내기 전에 `nr_last_round`가 오늘로 기록된다
  - `test_rest_command_sets_and_clears_rest_until`
  - `test_summary_new_projects_counts_nr_plan_rows_new_since_round_start`: `nr_plan`에서 `match_state='new'`이고 `received_at >=` 회차 시작인 행 수가 `format_summary`의 `new_projects`로 간다
  - `test_startup_closes_orphan_attempts_and_does_not_rerun_today`
  - `test_updates_from_other_chat_never_reach_handle_update`: 가짜 `TelegramClient`가 등록 대화방 것만 돌려주는 계약을 `run_forever` 한 바퀴 시험으로 확인
- [ ] **Step 2: 실행해 실패 확인** — FAIL.
- [ ] **Step 3: 구현** — 회차는 별도 스레드에서 돌고(`threading.Thread`), 스레드는 자기 DB 연결을 연다. 메인 루프는 `get_updates`로 듣고 `Command`는 `handle_update`로, 그 밖의 글은 회차가 대기 중일 때만 `inbox`에 넣는다. `tick`은 루프 한 바퀴마다 `regular_round_due`를 확인한다. 텔레그램 오류는 로그만 남기고 5초부터 60초까지 늘려 가며 다시 시도한다. 로그에는 메시지 본문 중 6자리 숫자만 있는 것을 쓰지 않는다. `정기 회차`는 `pick_due(conn, now, 5)`가 비면 "대상 기관이 없습니다"만 알린다.
- [ ] **Step 4: 통과 확인** → PASS.
- [ ] **Step 5: 커밋** — `feat(nr): 텔레그램 봇 본체`

### Task 9: 명령어, 상시 실행 등록, 문서

**Files:**
- Modify: `nara/cli.py`, `deploy/mac/install.sh`, `deploy/mac/README.md`, `README.md`
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes: Task 3의 기관 함수, Task 8의 `NrBot`, Task 2의 `Secrets`.
- Produces: `nara nr-org add <이름> <사업자번호> [--note]`, `nara nr-org list`, `nara nr-org enable|disable <사업자번호>`, `nara nr-bot`. `nr-bot`은 필요한 `.env` 키가 하나라도 없으면 키 이름(값 아님)을 말하고 종료한다. `install.sh`의 `JOBS`에 `nr-bot`이 들어가고 `RunAtLoad`+`KeepAlive`, 로그는 `data/logs/nr-bot.log`.

- [ ] **Step 1: 실패하는 시험** — `test_nr_org_add_list_disable_roundtrip`(출력에 사업자번호 하이픈 형식으로 보임), `test_nr_org_add_rejects_bad_bizno`, `test_nr_bot_exits_naming_missing_env_keys_without_values`
- [ ] **Step 2: 실행해 실패 확인** — `uv run pytest tests/test_cli.py -k nr_` → FAIL.
- [ ] **Step 3: 구현** — 기존 `user_app` 방식으로 `nr_org_app`을 만들고 `app.add_typer`로 `nr-org` 이름에 붙인다. `nr-bot`은 `NrBot`을 만들어 `run_forever()`를 부른다. 어댑터의 나라 앱 주소는 `http://127.0.0.1:8120`, 토큰은 `NARA_IMPORT_TOKEN`.
- [ ] **Step 4: 등록 스크립트와 문서** — `install.sh`에 `nr-bot` 작업을 더하고(맨 위 설명 주석 포함), `deploy/mac/README.md`에 ① 봇 만들기·`.env` 네 키 ② 확장 폴더 경로 ③ 처음 한 번 `playwright install chromium` ④ 텔레그램 지시 표를 쓴다. 루트 `README.md`에는 한 문단과 링크만 더한다.
- [ ] **Step 5: 전체 시험·린트** — `uv run pytest` 전부 통과, `uv run ruff check .` 오류 0.
- [ ] **Step 6: 수동 인수 확인** — 사용자가 맥에서 `deploy/mac/install.sh` 실행 → 텔레그램에서 `/상태` 응답 → `/수집 <등록 기관명>` → 인증번호 회신 → 설치계획 화면에 새 건이 들어오는지 확인.
- [ ] **Step 7: 커밋** — `feat(nr): nr-org·nr-bot 명령어와 맥 상시 실행 등록`
