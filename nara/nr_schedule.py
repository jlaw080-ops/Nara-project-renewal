"""정기 회차(평일 10시)를 열 시각 판단."""

from datetime import date, datetime, time, timedelta

REGULAR_HOUR = 10


def _eligible(day: date, last_round_on: date | None, rest_until: date | None) -> bool:
    return day.weekday() < 5 and day != last_round_on and (rest_until is None or day > rest_until)


def regular_round_due(now: datetime, last_round_on: date | None, rest_until: date | None) -> bool:
    """10시 이후에 켜져도 그날 안에 한 번은 연다."""
    return now.hour >= REGULAR_HOUR and _eligible(now.date(), last_round_on, rest_until)


def next_regular_at(now: datetime, last_round_on: date | None, rest_until: date | None) -> datetime:
    """다음 정기 회차 시각. 이미 열 때가 지났으면 지금."""
    for offset in range(0, 15):
        day = now.date() + timedelta(days=offset)
        if not _eligible(day, last_round_on, rest_until):
            continue
        start = datetime.combine(day, time(REGULAR_HOUR))
        return max(start, now) if offset == 0 else start
    raise ValueError("2주 안에 열 수 있는 날이 없다")
