"""설정과 자격 증명을 읽는다. 설정은 config.toml, 자격 증명은 .env."""

import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    title_required: tuple[str, ...]
    title_excluded: tuple[str, ...]
    org_excluded: tuple[str, ...]
    focus_orgs: tuple[str, ...]
    service_div_name: str
    skip_cancelled: bool
    # 이름이 정확히 같을 때만 관심 — 시 이름이 본부·사업소까지 잡으면 안 되는 곳(서울)
    focus_exact_orgs: tuple[str, ...] = ()
    # 설치계획서 기관명 → 나라 앱 기관명. 자동 규칙으로 안 되는 것만
    nr_org_aliases: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Secrets:
    g2b_api_key: str | None
    naver_client_id: str | None
    naver_client_secret: str | None
    anthropic_api_key: str | None
    secret_key: str | None = None
    host: str | None = None
    backup_remote: str | None = None
    backup_dir: str | None = None
    import_token: str | None = None
    # 신재생에너지센터 반자동 수집 봇(nr-bot)
    nr_phone: str | None = None
    telegram_token: str | None = None
    telegram_chat: int | None = None
    nr_extension_dir: str | None = None


def load_settings(path: Path) -> Settings:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    collect = data.get("collect", {})
    focus = data.get("focus", {})
    return Settings(
        title_required=tuple(collect.get("title_required", [])),
        title_excluded=tuple(collect.get("title_excluded", [])),
        org_excluded=tuple(collect.get("org_excluded", [])),
        focus_orgs=tuple(focus.get("orgs", [])),
        service_div_name=collect.get("service_div_name", "기술용역"),
        skip_cancelled=bool(collect.get("skip_cancelled", True)),
        focus_exact_orgs=tuple(focus.get("exact_orgs", [])),
        nr_org_aliases=tuple(data.get("nr", {}).get("org_aliases", {}).items()),
    )


def _read_env(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    pairs = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        pairs[key.strip()] = value.strip()
    return pairs


def load_secrets(env_path: Path | None = None) -> Secrets:
    raw = _read_env(env_path) if env_path else {}
    pick = lambda key: raw.get(key) or None  # noqa: E731
    return Secrets(
        g2b_api_key=pick("G2B_API_KEY"),
        naver_client_id=pick("NAVER_CLIENT_ID"),
        naver_client_secret=pick("NAVER_CLIENT_SECRET"),
        anthropic_api_key=pick("ANTHROPIC_API_KEY"),
        secret_key=pick("NARA_SECRET_KEY"),
        host=pick("NARA_HOST"),
        backup_remote=pick("NARA_BACKUP_REMOTE"),
        backup_dir=pick("NARA_BACKUP_DIR"),
        import_token=pick("NARA_IMPORT_TOKEN"),
        nr_phone=pick("NARA_NR_PHONE"),
        telegram_token=pick("NARA_TELEGRAM_TOKEN"),
        telegram_chat=_as_int(pick("NARA_TELEGRAM_CHAT")),
        nr_extension_dir=pick("NARA_NR_EXTENSION_DIR"),
    )


def _as_int(value: str | None) -> int | None:
    try:
        return int(value) if value else None
    except ValueError:
        return None
