"""신재생에너지센터 사이트 조작 — 로그인 응답 판별과 확장 상태 읽기, Playwright 어댑터."""

import contextlib
import dataclasses
import logging
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Literal

from nara.nr_review import save_reviews
from nara.nr_round import CrawlReport

log = logging.getLogger("nara.nr_site")

CodeOutcome = Literal["sent", "not_member", "error"]
_SENT_WORD = "전송되었습니다"
_DONE_MESSAGE = "모든 페이지를 처리했습니다"
# 휴대폰·사업자번호처럼 숫자가 긴 덩어리는 알림에 싣지 않는다
_LONG_DIGITS = re.compile(r"\d[\d-]{5,}\d")


def _mask(text: str) -> str:
    return _LONG_DIGITS.sub("***", text)


def classify_request_outcome(
    dialogs: list[str], signup_popup_opened: bool
) -> tuple[CodeOutcome, str]:
    """'인증번호 받기' 뒤의 알림창과 회원가입 창으로 결과를 가린다."""
    message = _mask(" ".join(dialogs)).strip() or "사이트 응답을 받지 못함"
    if any(_SENT_WORD in text for text in dialogs):
        return "sent", message
    if signup_popup_opened:
        return "not_member", message
    return "error", message


def parse_crawl_state(state: dict | None) -> CrawlReport:
    """확장이 저장해 둔 crawlState에서 진행 결과를 읽는다."""
    if not state:
        return CrawlReport(sent=0, errors=0, assist=False, finished=False)
    stats = state.get("stats") or {}
    ended = not state.get("running") and bool(state.get("endedAt"))
    # 확장은 끝까지 돌면 이 문구를 남기고, 오류로 멈추면 다른 문구와 lastError를 남긴다
    completed = ended and str(state.get("lastMessage", "")).startswith(_DONE_MESSAGE)
    problem = None
    if ended and not completed:
        problem = state.get("lastError") or state.get("lastMessage") or "알 수 없는 이유로 멈춤"
    return CrawlReport(
        sent=int(stats.get("nara", 0)),
        errors=int(stats.get("error", 0)),
        assist=bool(state.get("assist")),
        finished=completed,
        files=int(stats.get("files", 0)),
        file_errors=int(stats.get("fileErrors", 0)),
        problem=problem,
    )


LOGIN_URL = "https://nr.energy.or.kr/C0/CST_C0/login.do"
LIST_MARKER = "설치의무화 신청서 조회"  # 로그인한 화면에만 있는 메뉴 글자
REQUEST_WAIT_S = 8
LOGIN_WAIT_MS = 10_000
POLL_MS = 5_000
PANEL_START = "#nrcrawl-panel [data-act=start]"
PANEL_STOP = "#nrcrawl-panel [data-act=stop]"


def drop_cached_worker(profile_dir: Path) -> None:
    """프로필에 남은 확장 백그라운드 코드를 지워, 켤 때마다 폴더의 것을 읽게 한다.

    크로미움은 확장 파일(과 버전)이 바뀌어도 한 번 등록한 서비스 워커를 계속 쓴다.
    2027-01-01에 1.7.0을 놓고도 1.6.0 백그라운드가 돌아 첨부를 하나도 받지 못했다.
    수집 기록과 설정(chrome.storage)은 다른 폴더에 있어 그대로 남는다.
    """
    cache = Path(profile_dir) / "Default" / "Service Worker"
    if cache.exists():
        shutil.rmtree(cache)


class PlaywrightSite:
    """전용 Chromium에 확장을 불러 로그인하고, 확장의 [크롤링 시작]을 눌러 수집시킨다.

    Playwright 동기 API는 만든 스레드에서만 쓸 수 있다 — 회차 스레드 안에서 열고 닫는다.
    스파이크(2026-12-05)에서 확인한 것: 로그인하면 신청서 목록이 바로 보이고, 팝업은 자동으로
    열리며, 확장 상태는 서비스 워커의 chrome.storage.local('crawlState')로 읽는다.
    """

    def __init__(self, extension_dir: Path, profile_dir: Path, nara_url: str, nara_token: str):
        self._extension_dir, self._profile_dir = Path(extension_dir), Path(profile_dir)
        self._nara_url, self._nara_token = nara_url, nara_token
        self._dialogs: list[str] = []
        self._popups: list = []

    def __enter__(self) -> PlaywrightSite:
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        try:
            drop_cached_worker(self._profile_dir)
            ext = str(self._extension_dir.resolve())
            self._ctx = self._pw.chromium.launch_persistent_context(
                str(self._profile_dir.resolve()),
                headless=False,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            )
            self._sw = (
                self._ctx.service_workers[0]
                if self._ctx.service_workers
                else self._ctx.wait_for_event("serviceworker", timeout=15_000)
            )
            self._sw.evaluate(
                "async ([url, token]) => {"
                " await chrome.storage.sync.set({naraUrl: url});"
                " await chrome.storage.local.set({naraToken: token}); }",
                [self._nara_url, self._nara_token],
            )
            self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
            self._page.on("dialog", self._on_dialog)
            self._ctx.on("page", self._on_page)
            # 지난번에 비정상 종료했으면 앞 기관의 로그인 쿠키가 남아 있을 수 있다
            self._ctx.clear_cookies()
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_exc) -> None:
        with contextlib.suppress(Exception):
            self._ctx.close()
        with contextlib.suppress(Exception):
            self._pw.stop()

    def open_settings(self) -> None:
        """처음 한 번: 확장 설정 페이지를 열고, 사용자가 창을 닫을 때까지 기다린다.

        확장이 나라 앱 주소에 접근하려면 크롬의 권한 허용이 필요한데, 허용 창은 사람이 눌러야 뜬다.
        """
        extension_id = self._sw.url.split("/")[2]
        page = self._ctx.new_page()
        page.goto(f"chrome-extension://{extension_id}/options.html")
        page.wait_for_event("close", timeout=0)

    def _on_dialog(self, dialog) -> None:
        self._dialogs.append(dialog.message)
        with contextlib.suppress(Exception):
            dialog.accept()

    def _on_page(self, page) -> None:
        page.on("dialog", self._on_dialog)
        self._popups.append(page)

    def request_code(self, bizno: str, phone: str) -> tuple[CodeOutcome, str]:
        self._dialogs.clear()
        self._popups.clear()
        page = self._page
        page.goto(LOGIN_URL)
        page.locator("#user_bus_num").press_sequentially(re.sub(r"\D", "", bizno))
        page.locator("#user_phone_num").press_sequentially(re.sub(r"\D", "", phone))
        page.click("input.btn_cerdit")
        waited = 0
        while not self._dialogs and waited < REQUEST_WAIT_S * 1000:
            page.wait_for_timeout(200)
            waited += 200
        page.wait_for_timeout(1000)  # 가입 안 된 기관이면 알림 뒤에 회원가입 창이 열린다
        opened = bool(self._popups)
        for popup in self._popups:
            with contextlib.suppress(Exception):
                popup.close()
        return classify_request_outcome(list(self._dialogs), opened)

    def submit_code(self, code: str) -> bool:
        page = self._page
        page.locator("#user_identity_num").fill(code)
        page.click("#login_btn")
        try:
            page.get_by_text(LIST_MARKER).first.wait_for(timeout=LOGIN_WAIT_MS)
        except Exception:
            return False
        return True

    def _crawl_state(self) -> dict | None:
        return self._sw.evaluate(
            "async () => (await chrome.storage.local.get('crawlState')).crawlState ?? null"
        )

    def crawl(self, timeout_s: float, stop: threading.Event) -> CrawlReport:
        page = self._page
        # 앞 기관의 '끝남' 기록이 이번 수집으로 읽히지 않게 지운다
        self._sw.evaluate("() => chrome.storage.local.remove('crawlState')")
        page.locator(PANEL_START).click(timeout=20_000)
        deadline = time.monotonic() + timeout_s
        report = parse_crawl_state(None)
        while time.monotonic() < deadline:
            page.wait_for_timeout(POLL_MS)
            report = parse_crawl_state(self._crawl_state())
            if stop.is_set() or report.assist:
                with contextlib.suppress(Exception):
                    page.locator(PANEL_STOP).click(timeout=3_000)
                return report
            if report.finished:
                return self._with_reviews(report, stop)
            if report.problem:
                return report
        with contextlib.suppress(Exception):
            page.locator(PANEL_STOP).click(timeout=3_000)
        return report

    def _with_reviews(self, report: CrawlReport, stop: threading.Event) -> CrawlReport:
        """확장이 남긴 지열이용검토서 번호를 PDF로 저장하고 결과를 합친다."""
        reviews = (self._crawl_state() or {}).get("reviews") or []
        if not reviews:
            return report
        # 새 창의 확인 창을 자동으로 수락하는 처리를 잠시 뗀다 — 검토서는 수정 모드로 열린다
        self._ctx.remove_listener("page", self._on_page)
        try:
            saved, failed = save_reviews(
                self._ctx,
                self._page,
                self._sw,
                reviews,
                self._nara_url,
                self._nara_token,
                stop,
                self._profile_dir.parent / "nr-look-geo",
            )
        finally:
            self._ctx.on("page", self._on_page)
        return dataclasses.replace(
            report, files=report.files + saved, file_errors=report.file_errors + failed
        )

    def logout(self) -> None:
        """로그아웃을 누르고 쿠키를 지운다 — 다음 기관에 세션이 남지 않게."""
        if not self._click_logout():
            log.warning("로그아웃 버튼을 찾지 못해 쿠키만 지웠습니다")
        for popup in list(self._popups):
            with contextlib.suppress(Exception):
                popup.close()
        with contextlib.suppress(Exception):
            self._ctx.clear_cookies()

    def _click_logout(self) -> bool:
        """로그아웃 버튼은 글자 링크가 아닐 수 있다 — 글자·버튼 값·title·alt 순으로 찾는다."""
        page = self._page
        candidates = [
            page.get_by_text("로그아웃"),
            page.locator("input[value*='로그아웃']"),
            page.locator("[title*='로그아웃']"),
            page.locator("img[alt*='로그아웃']"),
        ]
        for locator in candidates:
            with contextlib.suppress(Exception):
                if locator.count():
                    locator.first.click(timeout=3_000)
                    page.wait_for_timeout(1_000)
                    return True
        return False
