from datetime import date, datetime

from nara.nr_schedule import next_regular_at, regular_round_due

MON = date(2026, 12, 7)
FRI = date(2026, 12, 11)


def at(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute)


def test_due_on_weekday_after_ten():
    assert regular_round_due(at(MON, 10), None, None) is True


def test_not_due_before_ten():
    assert regular_round_due(at(MON, 9, 59), None, None) is False


def test_not_due_on_weekend():
    assert regular_round_due(datetime(2026, 12, 12, 11), None, None) is False


def test_not_due_if_already_ran_today():
    assert regular_round_due(at(MON, 15), MON, None) is False


def test_not_due_through_rest_until_inclusive_but_due_next_day():
    rest = date(2026, 12, 8)
    assert regular_round_due(at(date(2026, 12, 8), 11), None, rest) is False
    assert regular_round_due(at(date(2026, 12, 9), 11), None, rest) is True


def test_due_when_mac_was_off_at_ten_and_wakes_at_noon():
    assert regular_round_due(at(MON, 12, 30), date(2026, 12, 4), None) is True


def test_next_regular_at_skips_weekend():
    assert next_regular_at(at(FRI, 11), FRI, None) == at(date(2026, 12, 14), 10)


def test_next_regular_at_waits_for_ten_today():
    assert next_regular_at(at(MON, 8), None, None) == at(MON, 10)


def test_next_regular_at_is_now_when_due_already():
    assert next_regular_at(at(MON, 13), None, None) == at(MON, 13)


def test_next_regular_at_skips_rest_days():
    rest = date(2026, 12, 9)
    assert next_regular_at(at(MON, 8), None, rest) == at(date(2026, 12, 10), 10)
