# 맥 미니를 상시 서버로 쓰기

맥 한 대가 조회 화면 서버, 수집 3회(09·12·15시), 백업(03시)을 모두 맡는다.
밖에서는 Tailscale Funnel 주소로 연다. 수집은 한 곳에서만 돌린다 — 두 컴퓨터가 함께 수집하면 결과가 엇갈린다.

## 1. 맥 설정 (사람)

- 시스템 설정 → 에너지: 잠자기 방지, 정전 후 자동 시작 켜기
- 사용자 자동 로그인 켜기 — LaunchAgent는 로그인해야 돈다
- Tailscale 앱 로그인 확인

## 2. 코드와 비밀값

```bash
brew install uv
git clone <저장소 주소> ~/dev/Nara-project-renewal   # 이미 있으면 git pull --ff-only
cd ~/dev/Nara-project-renewal
uv sync --frozen
uv run pytest -q
```

`.env`는 `.env.example`을 보고 채운다. 맥에서 바꿀 줄은 둘이다.

- `NARA_HOST` — 이 맥의 Funnel 호스트. `tailscale status --json`의 `Self.DNSName`에서 끝의 점을 뺀 값
- `NARA_BACKUP_DIR` — 이 맥에서 백업을 모을 폴더

`chmod 600 .env`로 다른 계정이 읽지 못하게 한다.

## 3. 데이터

기존 서버에서 수집을 멈추고 `nara backup`으로 만든 최신 사본을 `data/nara.db`로 풀어 둔다.
첨부 폴더 `data/attachments/`도 함께 옮긴다. 그 뒤 점검한다.

```bash
uv run nara doctor
```

## 4. 자동 실행 등록

```bash
deploy/mac/install.sh
launchctl list | grep local.nara
```

`data/nara.db`가 없으면 등록을 거부한다(빈 DB로 수집하는 사고 방지).
로그는 `data/logs/web.log`·`scheduler.log`·`backup.log`에 쌓인다.
코드를 새로 받아 의존성이 바뀌었으면 서버를 내리고 sync한 뒤 다시 등록한다 — 서버가 떠 있으면 `.venv`가 잠긴다.

```bash
deploy/mac/install.sh uninstall
git pull --ff-only && uv sync --frozen
deploy/mac/install.sh
```

## 5. 밖에서 열기 (Funnel)

```bash
/Applications/Tailscale.app/Contents/MacOS/Tailscale funnel --bg 8120
```

반드시 `serve --production`(등록 스크립트가 그렇게 띄운다)으로 띄운다.
그래야 프록시 너머 https 요청의 저장이 403으로 막히지 않는다.

## 6. 점검

- Funnel 주소에서 로그인 화면이 200으로 열린다
- 같은 출처 POST에 가짜 계정이면 401, 다른 출처 POST는 403
- 실제 계정으로 로그인해 저장까지 해 본다
- 재부팅 뒤 `launchctl list | grep local.nara`와 Tailscale 연결을 다시 확인한다
- 다음 날 `data/logs/scheduler.log`에 09시 수집, `NARA_BACKUP_DIR`에 03시 백업이 남았는지 본다

## 7. 신재생에너지센터 반자동 수집 봇 (선택)

위임받은 기관 계정으로 신재생에너지센터에 차례로 로그인해 설치계획서를 모은다. 인증번호는 텔레그램으로
사람이 회신한다. 설계는 `docs/superpowers/specs/2026-12-01-nr-semi-auto-login-design.md`에 있다.

1. 텔레그램 BotFather로 봇을 만들고, 그 봇에게 한 번 말을 건 뒤 대화방 번호를 확인한다.
2. `.env`에 네 값을 채운다 (`chmod 600 .env`). 값을 채팅이나 저장소에 올리지 않는다.
   `NARA_NR_PHONE`(인증 문자를 받을 본인 휴대폰), `NARA_TELEGRAM_TOKEN`, `NARA_TELEGRAM_CHAT`,
   `NARA_NR_EXTENSION_DIR`(크롬 확장 `extension` 폴더 경로). `NARA_IMPORT_TOKEN`도 있어야 한다.
3. 브라우저를 한 번 내려받고 위임받은 기관을 등록한다. 가입이 안 된 기관은 봇이 알아서 건너뛴다.

```bash
uv run playwright install chromium
uv run nara nr-org add "<기관명>" <사업자등록번호> --note "<위임 근거>"
uv run nara nr-org list
uv run nara nr-bot --setup   # 처음 한 번: 확장 설정 5번에서 [저장 후 연결 테스트] → 접근 허용 → 창 닫기
deploy/mac/install.sh
```

`--setup`은 봇 전용 브라우저(`data/nr-profile`)의 확장이 나라 앱 주소에 접근하도록 크롬 권한을 한 번 허용받는다.
이 권한이 없으면 수집 중 "나라 앱 전송 실패: Failed to fetch"로 멈추고, 봇이 그 이유를 텔레그램으로 알린다.
봇을 터미널에서 직접 띄워 시험하던 중이면 `install.sh` 전에 그 봇을 끈다 — 같은 토큰으로 두 봇이 받으면 텔레그램이 거부한다.

텔레그램 지시: `/수집`, `/수집 <기관명 일부>`, `/수집 <숫자>`, `/목록`, `/상태`, `/그만`, `/쉬기 <날짜>`.
평일 10시에는 봇이 먼저 "시작할까요?"를 묻고, 사용자가 "시작"이라고 답한 뒤에만 인증 문자를 요청한다.
로그는 `data/logs/nr-bot.log`에 쌓이고, 메시지 내용과 번호는 남기지 않는다.
