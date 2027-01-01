"""지열이용검토서 저장 — 진짜 Chromium으로 흉내 사이트를 열어 본다."""

import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from nara import nr_review

REVIEW = {"key": "2601150001", "no": "202500243", "brnum": "1234567890"}


class FakeServer(ThreadingHTTPServer):
    """사이트와 나라 앱을 한 서버로 흉내 낸다."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), FakeHandler)
        self.calls: list[str] = []
        self.files: list[tuple[dict, bytes]] = []
        self.logins_needed = 1
        self.attached = "검토서 원본.pdf"  # None이면 붙은 파일이 없다
        self.download = b"%PDF-1.7 original"

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}"


class FakeHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _reply(self, body: str | bytes):
        self.send_response(200)
        self.send_header("content-type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else body.encode())

    def do_GET(self):
        self._reply("<body>목록</body>")

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        path = urlsplit(self.path)
        self.server.calls.append(path.path)
        if path.path == nr_review.VIEW_PATH:
            form = parse_qs(body.decode())
            ready = self.server.calls.count(nr_review.SSO_PATH) >= self.server.logins_needed
            number = form["hidHEATH_USE_NO"][0]
            name = self.server.attached
            link = (
                f"<a onclick=\"javascript:fn_DownloadFile('{number}');\">{name}</a>"
                if name and ready
                else ""
            )
            select = nr_review.SELECT_PATH if ready else "/none.do"
            # 열자마자 확인 창을 띄우고 저장 주소를 부르는 최악의 화면
            self._reply(
                f"<body>지열이용검토서 <form id='formSearch'><input name='P_HEATH_USE_NO' "
                f"value='{number}'><input type='file' name='file_0'></form>{link}"
                "<script>window.print();"
                f"fetch('{select}', {{method: 'POST'}});"
                "if (confirm('저장?')) fetch('/accepted.do', {method: 'POST'});"
                "fetch('/I0/CST_I0/I0_01_01_030_pop_M.do', {method: 'POST'});</script></body>"
            )
        elif path.path == nr_review.FILE_PATH:
            assert REVIEW["no"].encode() in body
            self._reply(self.server.download)
        elif path.path == "/api/nr-plans/file":
            self.server.files.append((parse_qs(path.query), body))
            self._reply("{}")
        else:
            self._reply("")


class FakeWorker:
    def __init__(self):
        self.marks = []

    def evaluate(self, _js, args):
        self.marks.append(args)


@pytest.fixture
def server():
    server = FakeServer()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


@pytest.fixture
def ctx():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch(executable_path=os.environ.get("NARA_TEST_CHROMIUM"))
        except sync_api.Error:
            pytest.skip("Chromium이 설치되지 않음")
        yield browser.new_context()
        browser.close()


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(nr_review, "SETTLE_MS", 300)


def _save(ctx, server, stop=None, debug_dir=None):
    home, worker = ctx.new_page(), FakeWorker()
    home.goto(server.url)
    result = nr_review.save_reviews(
        ctx, home, worker, [REVIEW], server.url, "t", stop or threading.Event(), debug_dir
    )
    return result, worker


def test_the_original_file_is_saved_without_changing_the_site(ctx, server):
    result, worker = _save(ctx, server)
    assert result == (1, 0)
    query, body = server.files[0]
    assert query["kind"] == ["geo_review"] and query["key"] == ["2601150001"]
    assert query["name"] == ["검토서 원본.pdf"] and body == server.download
    assert worker.marks == [["2601150001", "reviewfile-202500243"]]
    assert "/accepted.do" not in server.calls
    assert not any(c.endswith("_M.do") for c in server.calls)
    assert len(ctx.pages) == 1  # 연 창은 닫는다


def test_the_screen_is_printed_when_no_file_is_attached(ctx, server):
    server.attached = None
    assert _save(ctx, server)[0] == (1, 0)
    query, body = server.files[0]
    assert query["name"] == ["지열이용검토서_202500243_화면.pdf"] and body.startswith(b"%PDF")


@pytest.mark.parametrize("sent", [b"<html>login</html>", b"", b"not a pdf"])
def test_a_wrong_download_is_a_failure(ctx, server, sent):
    server.download = sent
    result, worker = _save(ctx, server)
    assert result == (0, 1) and server.files == [] and worker.marks == []


def test_a_late_login_is_tried_once_more(ctx, server):
    server.logins_needed = 2
    assert _save(ctx, server)[0] == (1, 0)


def test_an_empty_screen_is_a_failure_not_a_file(ctx, server):
    server.logins_needed = 99
    result, worker = _save(ctx, server)
    assert result == (0, 1) and server.files == [] and worker.marks == []


def test_stop_leaves_the_rest_for_next_time(ctx, server):
    stop = threading.Event()
    stop.set()
    assert _save(ctx, server, stop)[0] == (0, 0)


def test_the_screen_is_kept_only_when_the_debug_folder_exists(ctx, server, tmp_path):
    _save(ctx, server, debug_dir=tmp_path / "none")
    assert list(tmp_path.iterdir()) == []
    _save(ctx, server, debug_dir=tmp_path)
    assert {p.suffix for p in tmp_path.iterdir()} == {".html", ".png"}
