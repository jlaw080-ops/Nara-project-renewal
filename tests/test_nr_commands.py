from datetime import date

import pytest
from nara.nr_commands import (
    CollectRequest,
    Command,
    parse_collect_arg,
    parse_command,
    parse_rest_arg,
)


def test_parse_command_returns_none_for_plain_text():
    assert parse_command("123456") is None
    assert parse_command("시작") is None


def test_parse_command_splits_name_and_arg():
    assert parse_command("/수집 강원대") == Command("collect", "강원대")
    assert parse_command("  /수집  ") == Command("collect", None)


@pytest.mark.parametrize(
    ("text", "name"),
    [("/목록", "list"), ("/상태", "status"), ("/그만", "stop"), ("/쉬기 12-20", "rest")],
)
def test_parse_command_known_names(text, name):
    assert parse_command(text).name == name


def test_parse_command_unknown_and_help():
    assert parse_command("/start").name == "unknown"
    assert parse_command("/도움말").name == "help"


def test_collect_arg_defaults_to_five():
    assert parse_collect_arg(None) == CollectRequest(5, None)
    assert parse_collect_arg("  ") == CollectRequest(5, None)


def test_collect_arg_number_capped_at_ten():
    assert parse_collect_arg("3") == CollectRequest(3, None)
    assert parse_collect_arg("25") == CollectRequest(10, None)


def test_collect_arg_text_is_query():
    assert parse_collect_arg("강원대") == CollectRequest(10, "강원대")


def test_collect_arg_zero_raises():
    with pytest.raises(ValueError):
        parse_collect_arg("0")


def test_rest_arg_formats_and_clear():
    today = date(2026, 12, 7)
    assert parse_rest_arg("2026-12-20", today) == date(2026, 12, 20)
    assert parse_rest_arg("12-20", today) == date(2026, 12, 20)
    assert parse_rest_arg("01-05", today) == date(2027, 1, 5)
    assert parse_rest_arg("해제", today) == "clear"


@pytest.mark.parametrize("arg", [None, "", "내일", "2026-13-40"])
def test_rest_arg_garbage_raises(arg):
    with pytest.raises(ValueError):
        parse_rest_arg(arg, date(2026, 12, 7))
