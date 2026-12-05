"""신재생에너지센터 사이트 조작 — 로그인 응답 판별과 확장 상태 읽기, Playwright 어댑터."""

import re
from typing import Literal

from nara.nr_round import CrawlReport

CodeOutcome = Literal["sent", "not_member", "error"]
_SENT_WORD = "전송되었습니다"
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
    return CrawlReport(
        sent=int(stats.get("nara", 0)),
        errors=int(stats.get("error", 0)),
        assist=bool(state.get("assist")),
        finished=not state.get("running") and bool(state.get("endedAt")),
    )
