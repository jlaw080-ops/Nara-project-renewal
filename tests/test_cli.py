from pathlib import Path

from typer.testing import CliRunner

from nara import __version__
from nara.cli import app


def test_version_command_prints_package_version():
    result = CliRunner().invoke(app, ["version"])
    assert result.exit_code == 0
    assert __version__ in result.stdout


def test_nr_dupes_lists_pairs_without_changing_anything(tmp_path):
    from nara.config import load_settings
    from nara.db import connect, migrate
    from nara.store import ensure_project, upsert_org

    path = tmp_path / "d.db"
    conn = connect(path)
    migrate(conn)
    settings = load_settings(Path("config.toml"))
    org = upsert_org(conn, "부산광역시 동구", settings, "2026-10-07T00:00:00")
    g2b = ensure_project(conn, org, "좌천 어울림파크 설계용역", "g2b", "2026-10-07T00:00:00")
    nr = ensure_project(conn, org, "좌천 어울림파크", "nr", "2026-10-07T00:00:00")
    conn.close()
    result = CliRunner().invoke(app, ["nr-dupes", "--db", str(path)])
    assert result.exit_code == 0
    assert f"#{nr}" in result.output and f"#{g2b}" in result.output
    empty = CliRunner().invoke(app, ["nr-dupes", "--db", str(path), "--region", "서울특별시"])
    assert "겹치는 후보가 없습니다" in empty.output


def test_nr_org_add_list_disable_roundtrip(tmp_path):
    db = str(tmp_path / "t.db")
    runner = CliRunner()
    added = runner.invoke(app, ["nr-org", "add", "가기관", "1128203209", "--db", db])
    assert added.exit_code == 0
    listed = runner.invoke(app, ["nr-org", "list", "--db", db])
    assert "가기관" in listed.output and "112-82-03209" in listed.output
    assert "사용 중지" not in listed.output
    runner.invoke(app, ["nr-org", "disable", "112-82-03209", "--db", db])
    assert "사용 중지" in runner.invoke(app, ["nr-org", "list", "--db", db]).output
    runner.invoke(app, ["nr-org", "enable", "112-82-03209", "--db", db])
    assert "사용 중지" not in runner.invoke(app, ["nr-org", "list", "--db", db]).output


def test_nr_org_add_rejects_bad_bizno(tmp_path):
    result = CliRunner().invoke(
        app, ["nr-org", "add", "가기관", "123", "--db", str(tmp_path / "t.db")]
    )
    assert result.exit_code == 1
    assert "10자리" in result.output


def test_nr_bot_exits_naming_missing_env_keys_without_values(tmp_path):
    env = tmp_path / ".env"
    env.write_text("NARA_TELEGRAM_TOKEN=SECRETTOKENVALUE\n", encoding="utf-8")
    result = CliRunner().invoke(app, ["nr-bot", "--db", str(tmp_path / "t.db"), "--env", str(env)])
    assert result.exit_code == 1
    assert "NARA_NR_PHONE" in result.output and "NARA_TELEGRAM_CHAT" in result.output
    assert "NARA_TELEGRAM_TOKEN" not in result.output
    assert "SECRETTOKENVALUE" not in result.output
