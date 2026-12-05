"""텔레그램 지시(/수집 등)를 해석한다."""

import re
from dataclasses import dataclass
from datetime import date
from typing import Literal

_NAMES = {
    "수집": "collect",
    "목록": "list",
    "상태": "status",
    "그만": "stop",
    "쉬기": "rest",
    "도움말": "help",
}


@dataclass(frozen=True)
class Command:
    name: str  # collect | list | status | stop | rest | help | unknown
    arg: str | None


@dataclass(frozen=True)
class CollectRequest:
    count: int
    query: str | None


def parse_command(text: str) -> Command | None:
    """/로 시작하지 않으면 지시가 아니므로 None."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    head, _, rest = stripped[1:].partition(" ")
    return Command(_NAMES.get(head, "unknown"), rest.strip() or None)


def parse_collect_arg(
    arg: str | None, regular_limit: int = 5, manual_max: int = 10
) -> CollectRequest:
    """없으면 정기 회차와 같은 수, 숫자면 그 수(최대 manual_max), 그 밖은 기관명 검색."""
    text = (arg or "").strip()
    if not text:
        return CollectRequest(regular_limit, None)
    if text.isdigit():
        count = int(text)
        if count < 1:
            raise ValueError("수집할 기관 수는 1 이상이어야 한다")
        return CollectRequest(min(count, manual_max), None)
    return CollectRequest(manual_max, text)


def parse_rest_arg(arg: str | None, today: date) -> date | Literal["clear"]:
    text = (arg or "").strip()
    if text == "해제":
        return "clear"
    full = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    short = re.fullmatch(r"(\d{1,2})-(\d{1,2})", text)
    try:
        if full:
            return date(int(full[1]), int(full[2]), int(full[3]))
        if short:
            picked = date(today.year, int(short[1]), int(short[2]))
            return picked if picked >= today else date(today.year + 1, picked.month, picked.day)
    except ValueError:
        pass
    raise ValueError("날짜는 YYYY-MM-DD 또는 MM-DD 형식이어야 한다 (풀려면 '해제')")
