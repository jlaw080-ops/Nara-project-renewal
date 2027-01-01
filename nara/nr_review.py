"""지열이용검토서 — 설치계획서 첨부가 아니라 지열 시스템(/I0)의 화면에 붙어 있다.

번호로 화면을 열어 거기 붙은 원본 파일을 받는다. 붙은 파일이 없으면 화면을 PDF로 저장한다.
사이트는 이 화면을 수정 모드("U")로 연다. 그래서 화면 안에서는 아무것도 누르지 않고,
아래 네 주소 말고는 POST를 막고, 알림·확인 창은 '취소'로 닫는다.
"""

import base64
import contextlib
import logging
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("nara.nr_review")

SSO_PATH = "/I0/CST_I0/loginSSO_cst.do"  # 지열 시스템 로그인. 사이트도 검토서를 열기 직전에 부른다
VIEW_PATH = "/I0/CST_I0/I0_01_01_030_pop.do"
SELECT_PATH = "/I0/CST_I0/I0_01_01_030_pop_S.do"  # 화면이 열리며 내용을 불러온다 (S는 조회)
FILE_PATH = "/I0/CST_I0_01/I0_01_01_030_cst_FDL.do"
# 저장(_pop_M.do)·삭제(_pop_D.do)를 포함해 나머지 POST는 모두 막는다
ALLOWED_POSTS = {SSO_PATH, VIEW_PATH, SELECT_PATH, FILE_PATH}
WRITE_PATH = re.compile(r"_(?:M|D|I|U)\d*\.do$", re.I)
MARK = "reviewfile"  # 확장 crawl.js의 REVIEW_MARK와 같아야 한다
SETTLE_MS = 4_000
TRIES = 2  # 지열 시스템 로그인이 늦게 먹으면 첫 화면이 비어 온다

_SSO_JS = """async (path) => { const r = await fetch(path, {method: 'POST',
  signal: AbortSignal.timeout(30000), headers: {'X-Requested-With': 'XMLHttpRequest'}});
  return r.status; }"""
_OPEN_JS = """([path, data]) => { const f = document.createElement('form');
  f.method = 'post'; f.action = path; f.target = '_blank';
  for (const [k, v] of Object.entries(data)) { const i = document.createElement('input');
    i.type = 'hidden'; i.name = k; i.value = v; f.appendChild(i); }
  document.body.appendChild(f); HTMLFormElement.prototype.submit.call(f); f.remove(); }"""
# 이 번호의 내려받기 링크가 있으면 파일 이름을 돌려준다
_LINK_JS = """(no) => {
  for (const a of document.querySelectorAll('[onclick*="fn_DownloadFile("]')) {
    const m = /fn_DownloadFile\\(\\s*['"]([^'"]+)/.exec(a.getAttribute('onclick'));
    if (m && m[1] === no) return a.textContent.trim() || 'file'; }
  return null; }"""
# fn_DownloadFile과 같은 폼을 보내되 화면을 옮기지 않고 내용을 받아 온다
_FETCH_JS = """async ([path, no]) => {
  const key = document.getElementById('hidHEATH_USE_NO'); if (key) key.value = no;
  const form = document.getElementById('formSearch');
  if (!form) return {error: '내려받기 폼이 없습니다'};
  const r = await fetch(path, {method: 'POST', body: new FormData(form),
    signal: AbortSignal.timeout(120000)});
  if (!r.ok) return {error: `내려받기 HTTP ${r.status}`};
  const blob = await r.blob();
  const url = await new Promise((done, fail) => { const f = new FileReader();
    f.onload = () => done(f.result); f.onerror = () => fail(f.error); f.readAsDataURL(blob); });
  return {data: url.slice(url.indexOf(',') + 1)}; }"""
_MARK_JS = """async ([key, mark]) => {
  const {crawlLog} = await chrome.storage.local.get('crawlLog');
  const got = crawlLog?.[key]?.files?.got; if (!got || got.includes(mark)) return;
  got.push(mark); await chrome.storage.local.set({crawlLog}); }"""


class ReviewError(Exception):
    """검토서 하나를 저장하지 못한 이유."""


def _guard(route) -> None:
    request = route.request
    path = urlsplit(request.url).path
    if request.method == "POST" and path in ALLOWED_POSTS:
        route.continue_()
    elif request.method in ("GET", "HEAD") and not WRITE_PATH.search(path):
        route.continue_()
    else:
        log.warning("검토서 화면의 요청을 막았습니다: %s %s", request.method, path)
        route.abort()


def _dismiss(dialog) -> None:
    with contextlib.suppress(Exception):
        dialog.dismiss()


def _watch(page) -> None:
    page.on("dialog", _dismiss)


def _check_file(data: bytes, name: str) -> None:
    """파일 대신 안내 화면이 왔거나 확장자와 내용이 다르면 받지 않은 것으로 친다."""
    if not data:
        raise ReviewError("빈 파일")
    if re.match(rb"\s*<(?:!doctype|html|script|head|body)", data[:200], re.I):
        raise ReviewError("파일 대신 안내 화면이 왔습니다")
    heads = {".pdf": (b"%PDF",), ".zip": (b"PK",), ".hwp": (b"\xd0\xcf", b"HWP"), ".hwpx": (b"PK",)}
    expected = heads.get(Path(name).suffix.lower())
    if expected and not any(head in data[:1024] for head in expected):
        raise ReviewError(f"{Path(name).suffix} 파일의 내용이 아닙니다")


def _attached(page, number: str) -> tuple[str, bytes] | None:
    for frame in page.frames:
        name = frame.evaluate(_LINK_JS, number)
        if name is None:
            continue
        got = frame.evaluate(_FETCH_JS, [FILE_PATH, number])
        if "error" in got:
            raise ReviewError(got["error"])
        data = base64.b64decode(got["data"])
        _check_file(data, name)
        return name, data
    return None


def _dump(page, debug_dir: Path | None, name: str) -> None:
    """점검용 폴더가 있을 때만 화면을 남긴다. 평소에는 폴더가 없어 아무것도 하지 않는다."""
    if debug_dir is None or not debug_dir.is_dir():
        return
    for n, frame in enumerate(page.frames):
        with contextlib.suppress(Exception):
            (debug_dir / f"{name}-f{n}.html").write_text(
                f"<!-- {frame.url} -->\n{frame.content()}", encoding="utf-8"
            )
    with contextlib.suppress(Exception):
        page.screenshot(path=debug_dir / f"{name}.png", full_page=True, timeout=10_000)


def _fetch(ctx, home, review: dict, debug_dir: Path | None) -> tuple[str, bytes]:
    """검토서를 열어 (파일 이름, 내용)을 받는다. 내용이 안 뜨면 다시 로그인해 한 번 더 연다."""
    number = review["no"]
    fields = {"hidHEATH_USE_NO": number, "hidMODE": "U", "hidBRNUM": review.get("brnum", "")}
    for attempt in range(1, TRIES + 1):
        status = home.evaluate(_SSO_JS, SSO_PATH)
        if status != 200:
            raise ReviewError(f"지열 시스템 로그인 HTTP {status}")
        loaded: list[int] = []

        def note(response, loaded=loaded) -> None:
            if urlsplit(response.url).path == SELECT_PATH:
                loaded.append(response.status)

        ctx.on("response", note)
        try:
            with ctx.expect_page(timeout=20_000) as opened:
                home.evaluate(_OPEN_JS, [VIEW_PATH, fields])
            page = opened.value
            try:
                with contextlib.suppress(Exception):
                    page.wait_for_load_state("load", timeout=20_000)
                page.wait_for_timeout(SETTLE_MS)
                _dump(page, debug_dir, f"review-{number}-{attempt}")
                if (file := _attached(page, number)) is not None:
                    return file
                if 200 in loaded:  # 내용은 불러왔는데 붙은 파일이 없다
                    page.emulate_media(media="screen")
                    # 창 너비가 1150px이라 A4에 맞게 줄인다
                    pdf = page.pdf(format="A4", scale=0.62, print_background=True)
                    return f"지열이용검토서_{number}_화면.pdf", pdf
            finally:
                page.close()
        finally:
            ctx.remove_listener("response", note)
    raise ReviewError("검토서 화면이 내용을 불러오지 못했습니다")


def _send(nara_url: str, token: str, review: dict, name: str, data: bytes) -> None:
    response = httpx.post(
        f"{nara_url.rstrip('/')}/api/nr-plans/file",
        params={"key": review["key"], "kind": "geo_review", "name": name},
        content=data,
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    if response.status_code != 200:
        raise ReviewError(f"나라 앱 저장 HTTP {response.status_code}")


def save_reviews(
    ctx,
    home,
    worker,
    reviews: list[dict],
    nara_url: str,
    token: str,
    stop,
    debug_dir: Path | None = None,
) -> tuple[int, int]:
    """(저장한 수, 실패한 수). 저장한 것은 확장 기록에 남겨 다음에 다시 받지 않는다."""
    saved = failed = 0
    ctx.add_init_script("window.print = () => {}")  # 인쇄 창이 뜨면 봇이 멈춘다
    ctx.route("**/*", _guard)
    ctx.on("page", _watch)
    try:
        for review in reviews:
            if stop.is_set():
                break
            try:
                _send(nara_url, token, review, *_fetch(ctx, home, review, debug_dir))
                worker.evaluate(_MARK_JS, [review["key"], f"{MARK}-{review['no']}"])
                saved += 1
            except Exception as exc:
                failed += 1
                reason = exc if isinstance(exc, ReviewError) else type(exc).__name__
                log.warning("지열이용검토서를 저장하지 못했습니다 (%s): %s", review["key"], reason)
    finally:
        ctx.remove_listener("page", _watch)
        ctx.unroute("**/*", _guard)
    return saved, failed
