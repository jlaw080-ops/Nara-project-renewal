import shutil
import socket
import subprocess
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import typer
from waitress import serve as waitress_serve

from nara import __version__
from nara.auth import add_user, list_users, normalize_email, reset_password, set_active
from nara.award import update_awards
from nara.backup import copy_to_dir, make_backup, prune_local
from nara.backup import upload as upload_backup
from nara.collect import backfill as run_backfill
from nara.collect import collect_range
from nara.config import Secrets, Settings, load_secrets, load_settings
from nara.db import attachments_dir, connect, migrate
from nara.dept import fill_saved_contacts, update_depts
from nara.doctor import run_checks
from nara.google import search_news
from nara.llm import adjudicate, ask_dept
from nara.migrate_sheets import import_tab
from nara.nr_bot import NrBot, configure_logging
from nara.nr_match import OVERLAP_MIN, overlaps
from nara.nr_org import add_org, list_orgs, set_enabled
from nara.runlog import run_log
from nara.settings_store import current_settings, seed_settings
from nara.slot import SLOTS, Step
from nara.slot import acquire as acquire_slot
from nara.slot import plan as slot_plan
from nara.slot import release as release_slot
from nara.status import update_statuses
from nara.telegram import TelegramClient
from nara.web.app import create_app

app = typer.Typer(help="나라장터 설계용역 수집·조사 도구")

DEFAULT_DB = Path("data/nara.db")
DEFAULT_CONFIG = Path("config.toml")
DEFAULT_ENV = Path(".env")
BACKUP_DIR = Path("data/sheet_backup")


def _open_db(db: Path):
    conn = connect(db)
    migrate(conn)
    return conn


def _load_settings(conn, config: Path) -> Settings:
    """파일은 처음 옮길 때와 기술 설정(service_div_name 등)에만 쓴다. 목록은 DB가 정본."""
    base = load_settings(config)
    seed_settings(conn, base, datetime.now().isoformat(timespec="seconds"))
    return current_settings(conn, base)


@app.callback()
def callback() -> None:
    """나라장터 설계용역 수집·조사 도구."""


@app.command()
def version() -> None:
    """버전을 출력한다."""
    typer.echo(f"nara {__version__}")


@app.command()
def collect(
    days: int = typer.Option(3, min=1, help="오늘로부터 며칠 전까지 조회할지"),
    db: Path = typer.Option(DEFAULT_DB, help="SQLite 경로"),
    config: Path = typer.Option(DEFAULT_CONFIG),
) -> None:
    """최근 N일치 설계용역 공고를 수집한다."""
    secrets = load_secrets(DEFAULT_ENV)
    if not secrets.g2b_api_key:
        typer.echo("G2B_API_KEY가 .env에 없습니다.", err=True)
        raise typer.Exit(code=1)

    end = datetime.now()
    begin = end - timedelta(days=days)
    conn = _open_db(db)
    settings = _load_settings(conn, config)
    with run_log(conn, "collect", f"--days {days}") as counters:
        with httpx.Client() as client:
            added = collect_range(conn, client, secrets.g2b_api_key, settings, begin, end, counters)
    typer.echo(f"수집 완료 — 조회 {counters.processed}건 / 신규 {added}건")


@app.command()
def backfill(
    days: int = typer.Option(365, min=1, help="며칠 전까지 소급할지"),
    chunk: int = typer.Option(3, min=1, help="한 번에 조회할 기간(일)"),
    org: str | None = typer.Option(
        None, help="이 이름이 들어간 수요기관만 묻고, 그중 관심기관 공고만 넣는다(예: 서울특별시)"
    ),
    db: Path = typer.Option(DEFAULT_DB),
    config: Path = typer.Option(DEFAULT_CONFIG),
) -> None:
    """과거 공고를 소급 수집한다. 중단해도 다음 실행에서 이어진다."""
    secrets = load_secrets(DEFAULT_ENV)
    if not secrets.g2b_api_key:
        typer.echo("G2B_API_KEY가 .env에 없습니다.", err=True)
        raise typer.Exit(code=1)

    conn = _open_db(db)
    settings = _load_settings(conn, config)
    args = f"--days {days}" + (f" --org {org}" if org else "")
    with run_log(conn, "backfill", args) as counters:
        with httpx.Client() as client:
            result = run_backfill(
                conn, client, secrets.g2b_api_key, settings, days, chunk, counters, org=org
            )
    state = "완료" if result.done else f"진행 중 — {result.cursor}까지"
    typer.echo(f"소급 수집 {state} / 신규 {result.added}건")


@app.command()
def doctor(db: Path = typer.Option(DEFAULT_DB, help="SQLite 경로")) -> None:
    """데이터가 서로 맞는지 점검한다. 아무것도 고치지 않는다."""
    # _open_db를 쓰지 않는다. 그건 migrate를 돌려 없는 파일을 만들어 버리므로,
    # --db에 오타를 내면 빈 DB를 새로 만들고 "이상 없음"이라고 답한다.
    # 문제를 시끄럽게 만드는 것이 이 명령의 존재 이유인데 정반대가 된다.
    if not db.exists():
        typer.echo(f"DB 파일이 없다: {db}", err=True)
        raise typer.Exit(code=1)
    conn = connect(db)
    findings = run_checks(conn, date.today().isoformat())
    if not findings:
        typer.echo("점검 통과 — 이상 없음")
        return
    for finding in findings:
        typer.echo(f"[{finding.check}] {finding.detail}")
    typer.echo(f"\n총 {len(findings)}건")
    raise typer.Exit(code=1)


@app.command()
def serve(
    port: int = typer.Option(8120, min=1, max=65535, help="포트"),
    db: Path = typer.Option(DEFAULT_DB, help="SQLite 경로"),
    env: Path = typer.Option(DEFAULT_ENV, help="비밀값 파일"),
    production: bool = typer.Option(False, "--production", help="서버용: waitress로 띄운다"),
    lan: bool = typer.Option(False, "--lan", help="사내망 공유: 다른 PC에서 접속하게 연다"),
    config: Path = typer.Option(DEFAULT_CONFIG, help="설정 파일"),
) -> None:
    """조회·입력 화면을 띄운다. 기본은 이 컴퓨터(127.0.0.1)에서만 열린다."""
    # _open_db를 쓰지 않는다. 없는 파일이면 위에서 멈춰야 한다 — doctor와 같은 이유.
    if not db.exists():
        typer.echo(f"DB 파일이 없다: {db}", err=True)
        raise typer.Exit(code=1)
    secrets = load_secrets(env)
    if not secrets.secret_key:
        typer.echo("NARA_SECRET_KEY가 .env에 없다 — 세션 서명 키 없이는 띄우지 않는다", err=True)
        raise typer.Exit(code=1)
    # 새 표가 없으면 만든다. 파일이 있으니 새 DB를 만들지는 않는다.
    conn = connect(db)
    migrate(conn)
    conn.close()
    settings = load_settings(config)
    if lan:
        _serve_lan(db, secrets, settings, port)
        return
    web = create_app(
        db,
        secret_key=secrets.secret_key,
        host=secrets.host,
        import_token=secrets.import_token,
        settings=settings,
    )
    if production:
        typer.echo(f"서버 모드: 127.0.0.1:{port} (밖은 Caddy·Tailscale Funnel이 https로 잇는다)")
        # waitress는 믿는 프록시가 없으면 X-Forwarded-Proto를 지운다. 이 컴퓨터의 프록시만 믿는다.
        waitress_serve(
            web,
            host="127.0.0.1",
            port=port,
            threads=8,
            trusted_proxy="127.0.0.1",
            trusted_proxy_headers={"x-forwarded-proto"},
        )
        return
    typer.echo(f"조회 화면: http://127.0.0.1:{port}  (끄려면 Ctrl+C)")
    # debug=True는 브라우저에서 코드를 실행하는 디버거를 연다. 로컬이어도 켜지 않는다.
    web.run(host="127.0.0.1", port=port, debug=False)


def _primary_ip() -> str | None:
    """바깥으로 나가는 기본 경로의 IP. UDP connect는 패킷을 보내지 않고 경로만 고른다."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.254.254.254", 1))
            return probe.getsockname()[0]
    except OSError:
        return None


def _lan_addresses() -> tuple[str, list[str]]:
    """(동료에게 알려 줄 IP, 믿을 호스트 이름 목록). 가상 어댑터 주소도 믿을 목록에는 넣는다."""
    name = socket.gethostname()
    try:
        ips = socket.gethostbyname_ex(name)[2]
    except OSError:
        ips = []
    primary = _primary_ip() or next(iter(ips), "127.0.0.1")
    hosts = [name.lower(), socket.getfqdn().lower(), primary, *ips]
    return primary, list(dict.fromkeys(h for h in hosts if not h.startswith("127.")))


def _serve_lan(db: Path, secrets: Secrets, settings: Settings, port: int) -> None:
    primary, hosts = _lan_addresses()
    web = create_app(
        db,
        secret_key=secrets.secret_key,
        host=secrets.host,
        lan_hosts=hosts,
        import_token=secrets.import_token,
        settings=settings,
    )
    typer.echo(f"사내망 공유: http://{primary}:{port}  (끄려면 Ctrl+C)")
    typer.echo(
        "· 사내망 안에서는 http라 비밀번호가 암호화되지 않는다. 다른 곳의 비밀번호는 쓰지 않는다."
    )
    typer.echo("· Windows 방화벽 창이 뜨면 '개인 네트워크'를 허용한다.")
    # 여러 사람이 동시에 쓰므로 개발용 서버 대신 waitress로 띄운다.
    waitress_serve(web, host="0.0.0.0", port=port, threads=8)


enrich_app = typer.Typer(help="수집한 공고에 정보를 덧붙인다")


def _scope(tier: str, project: int | None) -> str:
    """run_log에 남는 인자. 사업 하나만 봤으면 어느 사업인지 남긴다."""
    return f"--tier {tier}" + (f" --project {project}" if project is not None else "")


app.add_typer(enrich_app, name="enrich")


@enrich_app.command("award")
def enrich_award(
    tier: str = typer.Option("all", help="focus | rest | all"),
    group: int | None = typer.Option(None, help="비관심 기관 요일 그룹 1~5"),
    limit: int = typer.Option(300, min=1, help="한 번에 조회할 최대 건수"),
    db: Path = typer.Option(DEFAULT_DB),
    project: int | None = typer.Option(None, help="이 사업 공고만 (상세의 '다시 조회')"),
) -> None:
    """낙찰업체를 조회해 채운다."""
    if tier not in {"focus", "rest", "all"}:
        typer.echo(f"--tier는 focus | rest | all 중 하나여야 한다: {tier!r}", err=True)
        raise typer.Exit(code=1)
    secrets = load_secrets(DEFAULT_ENV)
    if not secrets.g2b_api_key:
        typer.echo("G2B_API_KEY가 .env에 없습니다.", err=True)
        raise typer.Exit(code=1)

    conn = _open_db(db)
    selected = None if tier == "all" else tier
    with run_log(conn, "enrich award", _scope(tier, project)) as counters:
        with httpx.Client() as client:
            updated = update_awards(
                conn,
                client,
                secrets.g2b_api_key,
                date.today().isoformat(),
                selected,
                group,
                limit,
                counters,
                project_id=project,
            )
    typer.echo(
        f"낙찰 조회 — 조회 {counters.processed}건 / 기록 {updated}건 / 실패 {counters.failed}건"
    )
    if counters.failed and not updated:
        typer.echo("전체 조회 실패 — API 키나 네트워크를 확인한다.", err=True)
        raise typer.Exit(code=1)


@enrich_app.command("status")
def enrich_status(
    tier: str = typer.Option("all", help="focus | rest | all"),
    limit: int = typer.Option(300, min=1, help="한 번에 볼 최대 사업 수"),
    budget: int = typer.Option(1200, min=1, help="시간 예산(초). 넘기면 저장하고 멈춘다"),
    db: Path = typer.Option(DEFAULT_DB),
    project: int | None = typer.Option(None, help="이 사업만 (상세의 '다시 조회')"),
) -> None:
    """진행현황을 판정해 쌓는다."""
    if tier not in {"focus", "rest", "all"}:
        typer.echo(f"--tier는 focus | rest | all 중 하나여야 한다: {tier!r}", err=True)
        raise typer.Exit(code=1)

    secrets = load_secrets(DEFAULT_ENV)
    skipped = []
    # 구글 뉴스 RSS는 키를 요구하지 않아 '건너뛴다' 안내가 없다. 대신 본문이
    # 오지 않아 제목만으로 신호를 읽는다 — 그 사실은 회차마다 말해 둔다.
    skipped.append("구글 뉴스는 기사 본문을 주지 않는다 — 제목만으로 읽어 미확인이 늘 수 있다")
    if not secrets.anthropic_api_key:
        skipped.append("Claude API 키가 없어 애매한 건을 미확인으로 남긴다")

    conn = _open_db(db)
    selected = None if tier == "all" else tier
    with httpx.Client() as client:

        def search(secrets_, query):
            return search_news(client, secrets_, query)

        with run_log(conn, "enrich status", _scope(tier, project)) as counters:
            run = update_statuses(
                conn,
                secrets,
                date.today().isoformat(),
                selected,
                limit,
                counters,
                search=search,
                adjudicator=adjudicate,
                budget_seconds=budget,
                project_id=project,
            )

    typer.echo(
        f"진행현황 — 확인 {run.checked}건 / 기록 {run.recorded}건 / "
        # run.searched는 '검색이 돌아간 건수'다 — 뉴스로 판정한 건수가
        # 아니다. 신호를 하나도 못 찾은 검색까지 세므로 '뉴스 근거'라는
        # 라벨은 없는 근거가 있다고 읽히게 한다. 숫자는 그대로 둔다.
        f"변화 없음 {run.skipped}건 / 뉴스 검색 {run.searched}건 / "
        f"LLM 호출 {run.asked_llm}건 / 응답 {run.asked_llm - run.llm_unanswered}건 / "
        f"실패 {counters.failed}건"
    )
    # 건너뛴 단계는 반드시 말한다. 조용히 넘어가면 규칙 판정만 돈 회차를
    # 완전한 판정으로 착각하게 된다.
    for note in skipped:
        typer.echo(note, err=True)
    # I1: 뉴스 검색 실패도 LLM 무응답과 똑같이 말한다. 401 하나로 전건이
    # 실패해도 예전에는 stdout의 "실패 0건"과 exit 0뿐이었다 — 유일한 흔적이
    # status_check.reason 안의 문자열 조각이라 무인 실행에서 아무도 못 읽었다.
    if run.search_failed:
        typer.echo(
            f"뉴스 검색에 실패한 건 {run.search_failed}건 — 네트워크나 구글 응답을 확인한다",
            err=True,
        )
    # R25: Claude 키가 있을 때만 이 숫자가 의미를 갖는다 — 키가 없어 못
    # 부른 경우는 위 skipped 안내로 이미 보고했다. 요청 모양이 실제
    # API로 검증된 적이 없어, 키를 넣은 뒤 400을 받으면 애매한 건이
    # 전부 조용히 미확인이 되고 "LLM 판정 0건"과 구분이 안 된다.
    if secrets.anthropic_api_key and run.llm_unanswered:
        typer.echo(
            f"LLM에 물었으나 답을 못 받은 건 {run.llm_unanswered}건 — 요청 모양이나 키를 확인한다",
            err=True,
        )
    if run.stopped_early:
        typer.echo(
            f"시간 예산 {budget}초를 넘겨 멈췄다. 다음 회차가 남은 대상을 이어받는다.",
            err=True,
        )
    # 대상 전원의 판정이 죽으면 기록은 늘 0이다 — 바뀐 것 없는 정상적인
    # 회차와 똑같이 보인다. enrich_award처럼 '기록 0건'을 기준으로 삼으면
    # 안 된다 — 여기선 아무것도 안 바뀐 정상적인 회차도 기록 0건이다.
    # '시도한 전부가 죽었다'만 실패다: checked한 만큼 failed일 때만 문다.
    if counters.failed and counters.failed == counters.processed:
        typer.echo("전체 판정 실패 — 사업 데이터나 판정 로직에 문제가 없는지 확인한다.", err=True)
        raise typer.Exit(code=1)


@enrich_app.command("dept")
def enrich_dept(
    tier: str = typer.Option("all", help="focus | rest | all"),
    group: int | None = typer.Option(None, help="비관심 기관 요일 그룹 1~5"),
    limit: int = typer.Option(300, min=1, help="한 번에 볼 최대 사업 수"),
    budget: int = typer.Option(1200, min=1, help="시간 예산(초). 넘기면 저장하고 멈춘다"),
    db: Path = typer.Option(DEFAULT_DB),
    project: int | None = typer.Option(None, help="이 사업만 (상세의 '다시 조회')"),
) -> None:
    """공고 첨부에서 실행부서를 찾는다."""
    if tier not in {"focus", "rest", "all"}:
        typer.echo(f"--tier는 focus | rest | all 중 하나여야 한다: {tier!r}", err=True)
        raise typer.Exit(code=1)
    secrets = load_secrets(DEFAULT_ENV)
    conn = _open_db(db)
    selected = None if tier == "all" else tier
    with run_log(conn, "enrich dept", _scope(tier, project)) as counters:
        with httpx.Client() as client:
            run = update_depts(
                conn,
                client,
                secrets,
                attachments_dir(db),
                selected,
                group,
                limit,
                counters,
                asker=ask_dept,
                budget_seconds=budget,
                project_id=project,
            )
    typer.echo(
        f"실행부서 — 조회 {run.checked}건 / 확정 규칙 {run.confirmed_rule}·"
        f"Claude {run.confirmed_llm} / 검토 필요 {run.review} / 못 찾음 {run.not_found} / "
        f"실패 {run.failed}"
    )
    if not secrets.anthropic_api_key:
        typer.echo("Claude API 키가 없어 애매한 건을 검토 필요로 남긴다")
    # 키를 처음 넣은 날 요청 모양이 틀려 전부 400이어도 '확정 Claude 0'과 구분되게 센다.
    if run.asked_llm:
        typer.echo(f"Claude에 물은 건 {run.asked_llm}건 중 답을 못 받은 건 {run.llm_unanswered}건")
    if run.llm_unanswered:
        typer.echo(
            "Claude 답을 못 받은 건은 다음 회차에 다시 묻는다 — 키나 요청 모양을 확인한다",
            err=True,
        )
    if run.stopped_early:
        typer.echo("시간 예산을 넘겨 멈췄다 — 다음 회차가 이어서 본다")
    if run.contacts_filled:
        typer.echo(f"담당자 연락처를 공고문에서 채운 사업 {run.contacts_filled}건")
    if run.failed and run.failed == run.checked:
        typer.echo("전체 조회 실패 — 네트워크를 확인한다.", err=True)
        raise typer.Exit(code=1)


@enrich_app.command("contacts")
def enrich_contacts(
    dry_run: bool = typer.Option(False, "--dry-run", help="무엇을 채울지만 보여 주고 쓰지 않는다"),
    db: Path = typer.Option(DEFAULT_DB),
) -> None:
    """받아 둔 공고문으로 확정된 실행부서의 실무 담당자 연락처를 한 번 채운다."""
    conn = _open_db(db)
    found = fill_saved_contacts(conn, attachments_dir(db), dry_run)
    for org, dept, pid, fields, staff in found:
        values = {
            "staff_name": staff.name,
            "staff_position": staff.position,
            "staff_tel": staff.tel,
        }
        shown = ", ".join(f"{f}={values[f]}" for f in fields)
        typer.echo(f"{org} {dept} #{pid}: {shown}")
    if dry_run:
        typer.echo(f"미리보기 {len(found)}건 — 실제로 채우려면 --dry-run 없이 실행")
    else:
        typer.echo(f"연락처 {len(found)}건을 채웠습니다")


user_app = typer.Typer(help="로그인 계정을 관리한다")
app.add_typer(user_app, name="user")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _fail(exc: ValueError) -> typer.Exit:
    typer.echo(str(exc), err=True)
    return typer.Exit(code=1)


@user_app.command("add")
def user_add(
    email: str = typer.Argument(..., help="로그인 이메일"),
    name: str = typer.Option(..., help="화면에 보일 이름"),
    db: Path = typer.Option(DEFAULT_DB),
) -> None:
    """계정을 만들고 임시 비밀번호를 한 번만 보인다."""
    conn = _open_db(db)
    try:
        temp = add_user(conn, email, name, _now())
    except ValueError as exc:
        raise _fail(exc) from exc
    typer.echo(f"계정을 만들었다: {normalize_email(email)}")
    typer.echo(f"임시 비밀번호(한 번만 보인다): {temp}")
    typer.echo("첫 로그인에서 비밀번호를 바꾸게 된다.")


@user_app.command("reset")
def user_reset(
    email: str = typer.Argument(...),
    db: Path = typer.Option(DEFAULT_DB),
) -> None:
    """임시 비밀번호를 다시 만들고 잠금을 푼다."""
    conn = _open_db(db)
    try:
        temp = reset_password(conn, email, _now())
    except ValueError as exc:
        raise _fail(exc) from exc
    typer.echo(f"임시 비밀번호(한 번만 보인다): {temp}")


@user_app.command("disable")
def user_disable(
    email: str = typer.Argument(...),
    db: Path = typer.Option(DEFAULT_DB),
) -> None:
    """로그인을 막는다. 수정 기록은 남긴다."""
    conn = _open_db(db)
    try:
        set_active(conn, email, False)
    except ValueError as exc:
        raise _fail(exc) from exc
    typer.echo(f"사용 중지: {normalize_email(email)}")


@user_app.command("list")
def user_list(db: Path = typer.Option(DEFAULT_DB)) -> None:
    """계정 목록."""
    conn = _open_db(db)
    for row in list_users(conn):
        state = "사용" if row["active"] else "사용 중지"
        last = row["last_login_at"] or "로그인 기록 없음"
        typer.echo(f"{row['email']}\t{row['name']}\t{state}\t{last}")


# 슬롯 단계 이름 → 지금 명령. 테스트가 가짜로 바꿔 끼운다.
# 명령 함수를 Typer 없이 직접 부르므로 인자를 하나도 빠뜨리면 안 된다 — 빠진 인자는 Typer의
# 기본값 객체(OptionInfo)가 그대로 들어와 SQL 바인딩에서 터진다(2026-10-11).
_STEP_RUNNERS: dict[str, Callable[..., None]] = {
    "collect": lambda db, config, days: collect(days=days, db=db, config=config),
    "enrich award": lambda db, config, tier, group: enrich_award(
        tier=tier, group=group, limit=300, db=db, project=None
    ),
    "enrich status": lambda db, config, tier: enrich_status(
        tier=tier, limit=300, budget=1200, db=db, project=None
    ),
    "enrich dept": lambda db, config, tier, group: enrich_dept(
        tier=tier, group=group, limit=300, budget=1200, db=db, project=None
    ),
}

run_app = typer.Typer(help="예약 실행")
app.add_typer(run_app, name="run")


# 목록의 '지금 실행'이 고르는 단계. 예약 슬롯과 같은 범위(관심기관)로 돈다.
MANUAL_STEPS = {
    "collect": Step("collect", {"days": 3}),
    "award": Step("enrich award", {"tier": "focus", "group": None}),
    "status": Step("enrich status", {"tier": "focus"}),
    "dept": Step("enrich dept", {"tier": "focus", "group": None}),
}


def _skip_locked(conn, command: str, args: str, now: datetime) -> None:
    stamp = now.isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO run_log (command, args, started_at, finished_at, status, message) "
        "VALUES (?, ?, ?, ?, 'partial', '앞 슬롯이 돌고 있어 건너뜀')",
        (command, args, stamp, stamp),
    )
    conn.commit()
    typer.echo("앞 실행이 아직 돌고 있다 — 이번 회차는 건너뛴다", err=True)
    raise typer.Exit(code=1)


def _run_locked(conn, runners: list[tuple[str, Callable[[], None]]]) -> list[str]:
    """잠금을 쥔 채 차례로 돈다. 한 단계가 실패해도 다음 단계를 돌고, 끝에 잠금을 푼다."""
    failed: list[str] = []
    try:
        for name, run in runners:
            try:
                run()
            except typer.Exit as exc:
                if exc.exit_code:
                    failed.append(name)
            except Exception as exc:  # 한 단계가 죽어도 다음 단계를 돈다
                failed.append(name)
                typer.echo(f"{name} 실패: {exc}", err=True)
    finally:
        release_slot(conn)
    return failed


def _step_runners(steps: list[Step], db: Path, config: Path) -> list[tuple[str, Callable]]:
    return [
        (s.name, lambda s=s: _STEP_RUNNERS[s.name](db=db, config=config, **s.options))
        for s in steps
    ]


@run_app.command("slot")
def run_slot(
    slot: str = typer.Argument(..., help="09 | 12 | 15"),
    db: Path = typer.Option(DEFAULT_DB),
    config: Path = typer.Option(DEFAULT_CONFIG),
) -> None:
    """그 시각에 할 일을 순서대로 돌린다. 한 단계가 실패해도 다음 단계를 돈다."""
    if slot not in SLOTS:
        typer.echo(f"슬롯은 {' | '.join(SLOTS)} 중 하나다: {slot!r}", err=True)
        raise typer.Exit(code=1)
    conn = _open_db(db)
    now = datetime.now()
    if not acquire_slot(conn, now):
        _skip_locked(conn, "run slot", slot, now)
    steps = slot_plan(slot, date.today().isoweekday())
    failed = _run_locked(conn, _step_runners(steps, db, config))
    if failed:
        typer.echo(f"실패한 단계: {', '.join(failed)}", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"슬롯 {slot} 완료")


@run_app.command("steps")
def run_steps(
    step: list[str] = typer.Option(..., "--step", help="collect | award | status | dept"),
    db: Path = typer.Option(DEFAULT_DB),
    config: Path = typer.Option(DEFAULT_CONFIG),
) -> None:
    """고른 단계만 예약 실행과 같은 순서·범위로 지금 돈다. 목록의 '지금 실행'이 부른다."""
    unknown = [s for s in step if s not in MANUAL_STEPS]
    if unknown:
        typer.echo(f"모르는 단계: {', '.join(unknown)} — {' | '.join(MANUAL_STEPS)}", err=True)
        raise typer.Exit(code=1)
    chosen = [s for s in MANUAL_STEPS if s in step]
    conn = _open_db(db)
    now = datetime.now()
    if not acquire_slot(conn, now):
        _skip_locked(conn, "run steps", " ".join(chosen), now)
    with run_log(conn, "run steps", " ".join(chosen)) as counters:
        runners = _step_runners([MANUAL_STEPS[s] for s in chosen], db, config)
        failed = _run_locked(conn, runners)
        counters.failed = len(failed)
    if failed:
        typer.echo(f"실패한 단계: {', '.join(failed)}", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"완료: {', '.join(chosen)}")


@run_app.command("project")
def run_project(
    project_id: int = typer.Argument(..., help="사업 번호"),
    db: Path = typer.Option(DEFAULT_DB),
    config: Path = typer.Option(DEFAULT_CONFIG),
) -> None:
    """사업 하나만 낙찰 → 진행현황 → 실행부서를 바로 다시 본다. 상세의 '다시 조회'가 부른다."""
    conn = _open_db(db)
    now = datetime.now()
    if not acquire_slot(conn, now):
        _skip_locked(conn, "run project", str(project_id), now)
    # 명령 함수를 Typer 없이 직접 부르므로 옵션을 다 넘긴다 — 빼면 Typer 기본값 객체가 들어간다.
    # 사업 하나만 보므로 tier·group은 뜻이 없고(project가 범위를 정한다) "all"·None으로 둔다.
    runners = [
        (
            "enrich award",
            lambda: enrich_award(tier="all", group=None, limit=300, db=db, project=project_id),
        ),
        (
            "enrich status",
            lambda: enrich_status(tier="all", limit=300, budget=1200, db=db, project=project_id),
        ),
        (
            "enrich dept",
            lambda: enrich_dept(
                tier="all", group=None, limit=300, budget=1200, db=db, project=project_id
            ),
        ),
    ]
    with run_log(conn, "run project", str(project_id)) as counters:
        failed = _run_locked(conn, runners)
        counters.failed = len(failed)
    if failed:
        typer.echo(f"실패한 단계: {', '.join(failed)}", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"사업 #{project_id} 다시 조회 완료")


@app.command("nr-dupes")
def nr_dupes(
    region: str = typer.Option("", help="기관 이름 앞부분 (예: 부산광역시)"),
    min_score: float = typer.Option(OVERLAP_MIN, "--min", help="이름 점수 하한 (0~1)"),
    db: Path = typer.Option(DEFAULT_DB, help="SQLite 경로"),
) -> None:
    """설치계획서로 만든 사업과 겹쳐 보이는 공고 사업을 보여 준다. 아무것도 고치지 않는다."""
    conn = _open_db(db)
    found = overlaps(conn, region, min_score)
    if not found:
        typer.echo("겹치는 후보가 없습니다")
        return
    for o in found:
        pair = f"#{o.nr_id} {o.nr_name}	#{o.project_id} {o.name}"
        typer.echo(f"{o.score:.2f}	{o.org_name}	{pair}")
    typer.echo(f"후보 {len(found)}쌍 — 같은 사업이면 웹 설치계획 화면에서 연결을 바꾸세요")


@app.command()
def backup(
    db: Path = typer.Option(DEFAULT_DB),
    out: Path = typer.Option(Path("data/backup"), help="서버 안 보관 폴더"),
    env: Path = typer.Option(DEFAULT_ENV, help="비밀값 파일"),
) -> None:
    """DB 백업본을 만들어 다른 폴더(NARA_BACKUP_DIR)나 원격(NARA_BACKUP_REMOTE)으로 보낸다."""
    if not db.exists():
        typer.echo(f"DB 파일이 없다: {db}", err=True)
        raise typer.Exit(code=1)
    secrets = load_secrets(env)
    remote, folder = secrets.backup_remote, secrets.backup_dir
    conn = _open_db(db)
    today = date.today()
    with run_log(conn, "backup", str(out)) as counters:
        packed = make_backup(db, out, today)
        prune_local(out, today)
        counters.processed = 1
        if not remote and not folder:
            counters.failed = 1
            typer.echo(
                "NARA_BACKUP_DIR·NARA_BACKUP_REMOTE가 .env에 없어 이 컴퓨터 안에만 남겼다", err=True
            )
        if folder:
            try:
                typer.echo(f"폴더로 복사: {copy_to_dir(packed, Path(folder), today)}")
                counters.updated += 1
            except OSError as exc:
                counters.failed += 1
                typer.echo(f"폴더로 복사하지 못했다: {exc}", err=True)
        if remote:
            try:
                upload_backup(packed, remote)
                counters.updated += 1
            except (OSError, subprocess.CalledProcessError) as exc:
                counters.failed += 1
                typer.echo(f"서버 밖으로 보내지 못했다: {exc}", err=True)
    typer.echo(f"백업: {packed}")
    if counters.failed:
        raise typer.Exit(code=1)


migrate_app = typer.Typer(help="외부 데이터를 가져온다")
app.add_typer(migrate_app, name="migrate")


@migrate_app.command("tsv")
def migrate_tsv(
    path: Path = typer.Argument(..., help="내려받은 시트 탭 TSV 파일"),
    tab: str = typer.Option(..., help="탭 이름"),
    db: Path = typer.Option(DEFAULT_DB),
    config: Path = typer.Option(DEFAULT_CONFIG),
) -> None:
    """시트 탭 TSV 한 개를 DB로 옮긴다. 원본은 그대로 보관한다."""
    conn = _open_db(db)
    settings = _load_settings(conn, config)
    now = datetime.now().isoformat(timespec="seconds")

    # 되돌릴 수 있도록 원본을 먼저 복사해 둔다.
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = BACKUP_DIR / f"{stamp}_{tab}.tsv"
    shutil.copy2(path, backup)

    with run_log(conn, "migrate tsv", f"{tab}") as counters:
        stats = import_tab(conn, tab, path.read_text(encoding="utf-8"), settings, now, counters)
        counters.updated = stats.notices + stats.projects
        counters.failed = stats.skipped

    typer.echo(f"원본 보관: {backup}")
    typer.echo(
        f"[{tab}] 시트 행 {stats.rows} / 처리 {stats.imported} / 신규 공고 {stats.notices} / "
        f"신규 수기사업 {stats.projects} / 설비 {stats.energy} / 진행현황 {stats.status} / "
        f"부서 {stats.dept} / 건너뜀 {stats.skipped}"
    )
    if stats.overwritten:
        typer.echo(f"웹에서 고친 칸을 시트 값으로 덮은 것 {len(stats.overwritten)}건:")
        for line in stats.overwritten:
            typer.echo(f"  {line}")
    if stats.skipped_with_data:
        typer.echo(
            f"내용이 있는데 수요기관·공고명이 비어 건너뛴 행 {len(stats.skipped_with_data)}건:",
            err=True,
        )
        for preview in stats.skipped_with_data:
            typer.echo(f"  {preview}", err=True)
        typer.echo("원본 TSV를 열어 확인한다. 자동으로 채우지 않는다.", err=True)
    if stats.unparsed_numbers:
        typer.echo(
            f"숫자로 읽지 못해 비워 둔 칸 {stats.unparsed_numbers}건:",
            err=True,
        )
        for preview in stats.unparsed_preview:
            typer.echo(f"  {preview}", err=True)
        typer.echo("시트에서 단위·기호를 빼고 숫자만 남긴 뒤 다시 이관한다.", err=True)
    typer.echo(
        f"물리 줄 {stats.physical_lines} / 복원 행 {stats.rows} / "
        f"병합 {stats.merges} / 절단 {stats.truncations}"
    )
    if stats.truncations:
        typer.echo(
            f"헤더보다 칸이 많아 잘린 행이 {stats.truncations}건 있다. "
            f"원본 TSV에서 열이 밀리지 않았는지 확인한다.",
            err=True,
        )
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()


NARA_LOCAL_URL = "http://127.0.0.1:8120"
nr_org_app = typer.Typer(help="신재생에너지센터에 위임받아 로그인하는 기관을 관리한다")
app.add_typer(nr_org_app, name="nr-org")


def _hyphen(bizno: str) -> str:
    return f"{bizno[:3]}-{bizno[3:5]}-{bizno[5:]}"


@nr_org_app.command("add")
def nr_org_add(
    name: str = typer.Argument(..., help="기관명"),
    bizno: str = typer.Argument(..., help="사업자등록번호(하이픈 있어도 된다)"),
    note: str | None = typer.Option(None, help="메모(위임 근거 등)"),
    db: Path = typer.Option(DEFAULT_DB),
) -> None:
    """위임받은 기관을 등록한다. 등록된 기관만 수집 대상이 된다."""
    conn = _open_db(db)
    try:
        org = add_org(conn, name, bizno, note)
    except ValueError as exc:
        raise _fail(exc) from exc
    typer.echo(f"등록: {org.name} {_hyphen(org.bizno)}")


@nr_org_app.command("list")
def nr_org_list(db: Path = typer.Option(DEFAULT_DB)) -> None:
    """등록된 기관과 마지막 확인."""
    conn = _open_db(db)
    for org in list_orgs(conn):
        state = "사용" if org.enabled else "사용 중지"
        last = (org.last_checked_at or "확인 전")[:10]
        typer.echo(f"{org.name}\t{_hyphen(org.bizno)}\t{state}\t{last}\t{org.last_result or '-'}")


def _nr_org_toggle(bizno: str, db: Path, enabled: bool) -> None:
    conn = _open_db(db)
    try:
        set_enabled(conn, bizno, enabled)
    except ValueError as exc:
        raise _fail(exc) from exc
    typer.echo("사용" if enabled else "사용 중지")


@nr_org_app.command("enable")
def nr_org_enable(bizno: str = typer.Argument(...), db: Path = typer.Option(DEFAULT_DB)) -> None:
    """기관을 다시 수집 대상에 넣는다."""
    _nr_org_toggle(bizno, db, True)


@nr_org_app.command("disable")
def nr_org_disable(bizno: str = typer.Argument(...), db: Path = typer.Option(DEFAULT_DB)) -> None:
    """위임이 끝난 기관을 수집 대상에서 뺀다."""
    _nr_org_toggle(bizno, db, False)


@app.command("nr-bot")
def nr_bot(
    db: Path = typer.Option(DEFAULT_DB),
    env: Path = typer.Option(DEFAULT_ENV, help="비밀값 파일"),
    setup: bool = typer.Option(
        False, "--setup", help="처음 한 번: 봇 전용 브라우저에서 나라 앱 접근 권한을 허용한다"
    ),
) -> None:
    """신재생에너지센터 반자동 수집 봇. 텔레그램 지시를 기다리고 평일 10시에 회차를 연다."""
    secrets = load_secrets(env)
    required = {
        "NARA_NR_PHONE": secrets.nr_phone,
        "NARA_TELEGRAM_TOKEN": secrets.telegram_token,
        "NARA_TELEGRAM_CHAT": secrets.telegram_chat,
        "NARA_NR_EXTENSION_DIR": secrets.nr_extension_dir,
        "NARA_IMPORT_TOKEN": secrets.import_token,
    }
    missing = [key for key, value in required.items() if value in (None, "")]
    if missing:
        typer.echo(f".env에 없는 값: {', '.join(missing)}", err=True)
        raise typer.Exit(code=1)
    configure_logging()
    _open_db(db).close()
    from nara.nr_site import PlaywrightSite  # 브라우저 의존성은 봇을 켤 때만 부른다

    extension = Path(secrets.nr_extension_dir).expanduser()
    profile = db.parent / "nr-profile"
    if setup:
        typer.echo(
            "확장 설정 창이 열립니다.\n"
            "5번 '나라 앱으로 보내기'에서 [저장 후 연결 테스트]를 누르고,\n"
            "크롬이 묻는 접근 권한을 허용하세요.\n"
            "'연결 성공'을 확인한 뒤 브라우저 창을 닫으면 끝납니다."
        )
        with PlaywrightSite(extension, profile, NARA_LOCAL_URL, secrets.import_token) as site:
            site.open_settings()
        return
    tg = TelegramClient(secrets.telegram_token, secrets.telegram_chat)
    bot = NrBot(
        db,
        tg,
        secrets.nr_phone,
        lambda: PlaywrightSite(extension, profile, NARA_LOCAL_URL, secrets.import_token),
    )
    bot.run_forever()
