"""지열이용검토서 — 첨부파일이 아니라 번호로 여는 화면이라, 열어서 PDF로 저장한다.

사이트는 조회 화면을 수정 모드("U")로 연다. 그래서 화면 안에서는 아무것도 누르지 않고,
저장·삭제 주소로 가는 요청은 막고, 알림·확인 창은 '취소'로 닫는다.
"""

import contextlib
import logging
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("nara.nr_review")

SSO_PATH = "/I0/CST_I0/loginSSO_cst.do"  # 지열 시스템 로그인. 사이트도 검토서를 열기 직전에 부른다
VIEW_PATH = "/I0/CST_I0/I0_01_01_030_pop.do"
# 이 사이트에서 저장·삭제 주소는 _M.do, _D.do처럼 끝난다
WRITE_PATH = re.compile(r"_(?:M|D|I|U|S)\d*\.do$", re.I)
SETTLE_MS = 4_000
TRIES = 2  # 지열 시스템 로그인이 늦게 먹으면 첫 화면이 비어 온다

_SSO_JS = """async (path) => { const r = await fetch(path, {method: 'POST',
  headers: {'X-Requested-With': 'XMLHttpRequest'}}); return r.status; }"""
_OPEN_JS = """([path, data]) => { const f = document.createElement('form');
  f.method = 'post'; f.action = path; f.target = '_blank';
  for (const [k, v] of Object.entries(data)) { const i = document.createElement('input');
    i.type = 'hidden'; i.name = k; i.value = v; f.appendChild(i); }
  document.body.appendChild(f); HTMLFormElement.prototype.submit.call(f); f.remove(); }"""
# 화면 글자와 입력칸 값. 검토서가 제대로 떴는지 번호로 확인한다
_TEXT_JS = """() => document.body.innerText + ' ' +
  [...document.querySelectorAll('input:not([type=hidden]),textarea,select')]
    .map(e => e.value).join(' ')"""
_MARK_JS = """async ([key, mark]) => {
  const {crawlLog} = await chrome.storage.local.get('crawlLog');
  const got = crawlLog?.[key]?.files?.got; if (!got || got.includes(mark)) return;
  got.push(mark); await chrome.storage.local.set({crawlLog}); }"""


class ReviewError(Exception):
    """검토서 하나를 저장하지 못한 이유."""


def _guard(route) -> None:
    path = urlsplit(route.request.url).path
    if WRITE_PATH.search(path):
        log.warning("검토서 화면의 저장·삭제 요청을 막았습니다: %s", path)
        route.abort()
    else:
        route.continue_()


def _dismiss(dialog) -> None:
    with contextlib.suppress(Exception):
        dialog.dismiss()


def _watch(page) -> None:
    page.on("dialog", _dismiss)


def _shown(page, number: str) -> bool:
    for frame in page.frames:
        with contextlib.suppress(Exception):
            if number in frame.evaluate(_TEXT_JS):
                return True
    return False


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


def _render(ctx, home, review: dict, debug_dir: Path | None) -> bytes:
    """검토서를 열어 PDF로 만든다. 번호가 보이지 않으면 다시 로그인해 한 번 더 연다."""
    number = review["no"]
    fields = {"hidHEATH_USE_NO": number, "hidMODE": "U", "hidBRNUM": review.get("brnum", "")}
    for attempt in range(1, TRIES + 1):
        status = home.evaluate(_SSO_JS, SSO_PATH)
        if status != 200:
            raise ReviewError(f"지열 시스템 로그인 HTTP {status}")
        with ctx.expect_page(timeout=20_000) as opened:
            home.evaluate(_OPEN_JS, [VIEW_PATH, fields])
        page = opened.value
        try:
            with contextlib.suppress(Exception):
                page.wait_for_load_state("load", timeout=20_000)
            page.wait_for_timeout(SETTLE_MS)
            _dump(page, debug_dir, f"review-{number}-{attempt}")
            if _shown(page, number):
                page.emulate_media(media="screen")
                # 창 너비가 1150px이라 A4에 맞게 줄인다
                return page.pdf(format="A4", scale=0.62, print_background=True)
        finally:
            page.close()
    raise ReviewError("화면에 검토서 번호가 나오지 않습니다")


def _send(nara_url: str, token: str, review: dict, pdf: bytes) -> None:
    response = httpx.post(
        f"{nara_url.rstrip('/')}/api/nr-plans/file",
        params={
            "key": review["key"],
            "kind": "geo_review",
            "name": f"지열이용검토서_{review['no']}.pdf",
        },
        content=pdf,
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
                _send(nara_url, token, review, _render(ctx, home, review, debug_dir))
                worker.evaluate(_MARK_JS, [review["key"], f"review-{review['no']}"])
                saved += 1
            except Exception as exc:
                failed += 1
                reason = exc if isinstance(exc, ReviewError) else type(exc).__name__
                log.warning("지열이용검토서를 저장하지 못했습니다 (%s): %s", review["key"], reason)
    finally:
        ctx.remove_listener("page", _watch)
        ctx.unroute("**/*", _guard)
    return saved, failed
