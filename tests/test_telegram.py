import httpx
import pytest

from nara.telegram import TelegramClient, TelegramError

TOKEN = "123456:SECRET-TOKEN"
CHAT = 777


def _client(handler) -> TelegramClient:
    return TelegramClient(TOKEN, CHAT, client=httpx.Client(transport=httpx.MockTransport(handler)))


def _msg(update_id, chat, text=None, message_id=1):
    message = {"message_id": message_id, "chat": {"id": chat}}
    if text is not None:
        message["text"] = text
    return {"update_id": update_id, "message": message}


def test_get_updates_returns_only_registered_chat_text_messages():
    result = [
        _msg(10, CHAT, "/상태", 1),
        _msg(11, 999, "123456", 2),
        _msg(12, CHAT, None, 3),
        _msg(13, CHAT, "시작", 4),
    ]
    poll = _client(lambda r: httpx.Response(200, json={"ok": True, "result": result})).get_updates(
        None
    )
    assert [(u.message_id, u.text) for u in poll.updates] == [(1, "/상태"), (4, "시작")]


def test_get_updates_next_offset_advances_past_dropped_updates():
    result = [_msg(10, CHAT, "a"), _msg(11, 999, "b")]
    poll = _client(lambda r: httpx.Response(200, json={"ok": True, "result": result})).get_updates(
        None
    )
    assert poll.next_offset == 12


def test_get_updates_without_updates_keeps_offset_unset():
    poll = _client(lambda r: httpx.Response(200, json={"ok": True, "result": []})).get_updates(None)
    assert poll.updates == [] and poll.next_offset is None


def test_send_returns_message_id():
    seen = {}

    def handler(request):
        seen["body"] = request.content.decode()
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    assert _client(handler).send("안녕") == 42
    assert "안녕" in seen["body"] or "\\uc548" in seen["body"]


def test_delete_returns_false_when_api_says_not_ok():
    client = _client(lambda r: httpx.Response(400, json={"ok": False, "description": "too old"}))
    assert client.delete(5) is False


def test_delete_returns_true_on_ok():
    client = _client(lambda r: httpx.Response(200, json={"ok": True, "result": True}))
    assert client.delete(5) is True


def test_errors_never_contain_token_on_http_failure():
    client = _client(lambda r: httpx.Response(500, text="boom"))
    with pytest.raises(TelegramError) as caught:
        client.send("x")
    assert TOKEN not in str(caught.value) and "SECRET" not in str(caught.value)


def test_errors_never_contain_token_on_connection_failure():
    def handler(request):
        raise httpx.ConnectError("cannot reach " + str(request.url))

    client = _client(handler)
    with pytest.raises(TelegramError) as caught:
        client.get_updates(None)
    assert "SECRET" not in str(caught.value)
    assert "SECRET" not in repr(caught.value.__cause__)
    assert caught.value.__suppress_context__ is True


def test_get_updates_carries_message_date():
    item = {
        "update_id": 3,
        "message": {"message_id": 1, "chat": {"id": CHAT}, "text": "/수집", "date": 1_700_000_000},
    }
    poll = _client(lambda r: httpx.Response(200, json={"ok": True, "result": [item]})).get_updates(
        None
    )
    assert poll.updates[0].date == 1_700_000_000
    assert poll.updates[0].update_id == 3
