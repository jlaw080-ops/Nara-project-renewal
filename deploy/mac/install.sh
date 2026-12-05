#!/usr/bin/env bash
# 맥에서 nara를 상시 서버로 등록한다 (launchd LaunchAgent).
#   web     로그인과 함께 `nara serve --production`, 꺼지면 다시 켠다
#   slot-09·slot-12·slot-15  매일 그 시각에 `nara run slot HH`
#   backup  매일 03:00 `nara backup`
#   nr-bot  로그인과 함께 `nara nr-bot`(신재생에너지센터 반자동 수집 텔레그램 봇), 꺼지면 다시 켠다.
#           .env에 봇 값이 없으면 등록하지 않는다
# 사용법: deploy/mac/install.sh            등록(이미 있으면 새로 고침)
#         deploy/mac/install.sh uninstall  등록 해제
# 저장소 폴더와 uv 위치는 실행할 때 찾는다. 개인 경로를 이 파일에 적지 않는다.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
UV="$(command -v uv || true)"
AGENTS="$HOME/Library/LaunchAgents"
PREFIX="local.nara"
DOMAIN="gui/$(id -u)"
JOBS=(web slot-09 slot-12 slot-15 backup nr-bot)

unload_all() {
  for job in "${JOBS[@]}"; do
    launchctl bootout "$DOMAIN/$PREFIX.$job" 2>/dev/null || true
    rm -f "$AGENTS/$PREFIX.$job.plist"
  done
}

if [[ "${1:-}" == "uninstall" ]]; then
  unload_all
  echo "등록 해제 완료"
  exit 0
fi

[[ -n "$UV" ]] || { echo "uv를 찾지 못했다. brew install uv 후 다시 실행한다." >&2; exit 1; }
[[ -f "$REPO/.env" ]] || { echo "$REPO/.env 가 없다." >&2; exit 1; }
[[ -f "$REPO/data/nara.db" ]] || {
  echo "$REPO/data/nara.db 가 없다. 빈 DB로 수집하면 기존 데이터와 엇갈리므로 DB를 먼저 옮긴다." >&2
  exit 1
}
mkdir -p "$REPO/data/logs" "$AGENTS"

# write_plist <이름> <로그 파일> <추가 키 XML> <uv 뒤 인자...>
write_plist() {
  local name="$1" log="$2" extra="$3"; shift 3
  local args="    <string>$UV</string>"
  for a in "$@"; do args+=$'\n'"    <string>$a</string>"; done
  cat > "$AGENTS/$PREFIX.$name.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$PREFIX.$name</string>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>ProgramArguments</key>
  <array>
$args
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$(dirname "$UV"):/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONIOENCODING</key><string>utf-8</string>
  </dict>
  <key>StandardOutPath</key><string>$REPO/data/logs/$log</string>
  <key>StandardErrorPath</key><string>$REPO/data/logs/$log</string>
$extra
</dict>
</plist>
EOF
}

at() {  # at <시> <분>
  printf '  <key>StartCalendarInterval</key>\n  <dict><key>Hour</key><integer>%d</integer><key>Minute</key><integer>%d</integer></dict>' "$1" "$2"
}

unload_all

write_plist web web.log \
  $'  <key>RunAtLoad</key><true/>\n  <key>KeepAlive</key><true/>\n  <key>ThrottleInterval</key><integer>10</integer>' \
  run nara serve --production
for hh in 09 12 15; do
  write_plist "slot-$hh" scheduler.log "$(at "$((10#$hh))" 0)" run nara run slot "$hh"
done
write_plist backup backup.log "$(at 3 0)" run nara backup
# 봇 값이 .env에 없으면 등록하지 않는다 — 시작하자마자 종료하며 계속 다시 켜지는 것을 막는다
if grep -qE '^NARA_TELEGRAM_TOKEN=.+' "$REPO/.env" && grep -qE '^NARA_NR_PHONE=.+' "$REPO/.env"; then
  write_plist nr-bot nr-bot.log \
    $'  <key>RunAtLoad</key><true/>\n  <key>KeepAlive</key><true/>\n  <key>ThrottleInterval</key><integer>30</integer>' \
    run nara nr-bot
else
  echo "nr-bot: .env에 NARA_TELEGRAM_TOKEN·NARA_NR_PHONE이 없어 등록하지 않았다"
fi

for job in "${JOBS[@]}"; do
  [[ -f "$AGENTS/$PREFIX.$job.plist" ]] || continue
  plutil -lint -s "$AGENTS/$PREFIX.$job.plist"
  launchctl bootstrap "$DOMAIN" "$AGENTS/$PREFIX.$job.plist"
done

echo "등록 완료. 상태: launchctl list | grep $PREFIX"
echo "로그: $REPO/data/logs/{web,scheduler,backup,nr-bot}.log"
