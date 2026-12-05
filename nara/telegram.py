"""텔레그램 봇 API 최소 클라이언트. long polling으로 받고, 등록된 대화방 것만 돌려준다.

요청 주소에 봇 토큰이 들어가므로 예외 메시지·원인에 주소를 싣지 않는다.
"""

from dataclasses import dataclass

import httpx

API = "https://api.telegram.org"


class TelegramError(Exception):
    """텔레그램 호출 실패. 메시지에 요청 주소(토큰)를 넣지 않는다."""


@dataclass(frozen=True)
class Update:
    update_id: int
    message_id: int
    text: str
    date: int = 0  # 보낸 시각(초). 0이면 모른다


@dataclass(frozen=True)
class Poll:
    updates: list[Update]
    next_offset: int | None


class TelegramClient:
    def __init__(self, token: str, chat_id: int, *, client: httpx.Client | None = None):
        self._token = token
        self._chat_id = chat_id
        self._http = client or httpx.Client()

    def _call(self, method: str, payload: dict, timeout_s: float = 30) -> dict:
        try:
            response = self._http.post(
                f"{API}/bot{self._token}/{method}", json=payload, timeout=timeout_s
            )
        except httpx.HTTPError as exc:
            raise TelegramError(f"{method} 연결 실패: {type(exc).__name__}") from None
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code != 200 or not body.get("ok"):
            raise TelegramError(f"{method} 실패: HTTP {response.status_code}")
        return body

    def get_updates(self, offset: int | None, timeout_s: int = 30) -> Poll:
        payload: dict = {"timeout": timeout_s, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        raw = self._call("getUpdates", payload, timeout_s + 10)["result"]
        updates = []
        for item in raw:
            message = item.get("message") or {}
            text = message.get("text")
            if message.get("chat", {}).get("id") == self._chat_id and text is not None:
                updates.append(
                    Update(item["update_id"], message["message_id"], text, message.get("date", 0))
                )
        next_offset = max((item["update_id"] for item in raw), default=None)
        return Poll(updates, None if next_offset is None else next_offset + 1)

    def send(self, text: str) -> int:
        body = self._call("sendMessage", {"chat_id": self._chat_id, "text": text})
        return body["result"]["message_id"]

    def delete(self, message_id: int) -> bool:
        try:
            self._call("deleteMessage", {"chat_id": self._chat_id, "message_id": message_id})
        except TelegramError:
            return False
        return True
