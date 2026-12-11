#!/usr/bin/env bash
# worker 컨테이너의 감시 스크립트(docker-compose.yml의 worker.command)를 대역 프로세스로 검증한다.
#
# 사용법:
#   bash scripts/test_supervisor.sh              # compose 파일에서 스크립트를 꺼내 검사 (CI)
#   bash scripts/test_supervisor.sh <파일>       # 이미 꺼내 둔 스크립트 파일로 검사
#
# 스택을 띄우지 않는다. 필요한 것은 bash와 (스크립트를 꺼낼 때만) docker compose·python3.
# 신호 동작을 보는 검사라 Linux에서 돌린다(Windows의 Git Bash는 신호 전달이 다르다).
set -u

here="$(cd "$(dirname "$0")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

if [ "$#" -ge 1 ]; then
  supervisor="$1"
else
  supervisor="$work/supervisor.sh"
  # `docker compose config`는 `$`를 `$$`로 적어 내보낸다 — 컨테이너가 받는 형태(`$`)로 되돌린다.
  (cd "$here/.." && docker compose config --format json) | python3 -c '
import json, sys
# 바이트로 읽고 쓴다 — 로캘이 UTF-8이 아닌 환경에서도 한글 주석이 깨지지 않게
command = json.loads(sys.stdin.buffer.read().decode("utf-8"))["services"]["worker"]["command"]
assert command[:2] == ["bash", "-c"], command[:2]
sys.stdout.buffer.write(command[2].replace("$$", "$").encode("utf-8"))
' >"$supervisor" || { echo "FAIL: compose 파일에서 감시 스크립트를 꺼내지 못함"; exit 1; }
fi

# 컨테이너에서와 같은 형태로 부른다: bash -c <스크립트> supervise <명령>...
script="$(cat "$supervisor")"

# --- 대역 자식들. 첫 인자는 흔적을 남길 파일 이름 ---
# 오래 사는 자식: SIGTERM을 받으면 흔적을 남기고 0으로 끝난다.
cat >"$work/steady.sh" <<'EOF'
trap 'echo term >"$1"; exit 0' TERM
echo started >"$1.started"
while :; do sleep 0.1; done
EOF
# 정리에 2초가 걸리는 자식 (Arq의 잡 취소 + on_shutdown 대역).
cat >"$work/slow.sh" <<'EOF'
trap 'sleep 2; echo cleaned >"$1"; exit 0' TERM
echo started >"$1.started"
while :; do sleep 0.1; done
EOF
# 스스로 끝나는 자식: 둘째 인자가 종료 코드.
cat >"$work/dies.sh" <<'EOF'
sleep 0.5
exit "$2"
EOF

failures=0
check() { # check <설명> <조건...>
  local label="$1"
  shift
  if "$@"; then echo "  ok   $label"; else echo "  FAIL $label"; failures=$((failures + 1)); fi
}
wait_started() { # 자식들이 trap을 건 뒤에 신호를 보내기 위해 기다린다
  local f
  for f in "$@"; do
    for _ in $(seq 50); do [ -e "$f.started" ] && break; sleep 0.1; done
  done
}

echo "(a) 감시 스크립트에 SIGTERM → 두 자식이 SIGTERM을 받고, 기다린 뒤 0으로 끝난다"
bash -c "$script" supervise "bash $work/steady.sh $work/a1" "bash $work/steady.sh $work/a2" &
sup=$!
wait_started "$work/a1" "$work/a2"
kill -TERM "$sup"
wait "$sup"
code=$?
check "종료 코드 0 (실제: $code)" [ "$code" -eq 0 ]
check "첫째 자식이 SIGTERM을 받음" [ "$(cat "$work/a1" 2>/dev/null)" = term ]
check "둘째 자식이 SIGTERM을 받음" [ "$(cat "$work/a2" 2>/dev/null)" = term ]

echo "(b) 자식 하나가 스스로 끝남(코드 3) → 다른 자식을 끝내고 0이 아닌 코드로 끝난다"
bash -c "$script" supervise "bash $work/dies.sh $work/b1 3" "bash $work/steady.sh $work/b2" 2>/dev/null &
sup=$!
wait "$sup"
code=$?
check "종료 코드가 0이 아님 (실제: $code)" [ "$code" -ne 0 ]
check "남은 자식이 SIGTERM을 받음" [ "$(cat "$work/b2" 2>/dev/null)" = term ]

echo "(b') 자식이 0으로 스스로 끝나도 실패로 본다"
bash -c "$script" supervise "bash $work/steady.sh $work/c1" "bash $work/dies.sh $work/c2 0" 2>/dev/null &
sup=$!
wait "$sup"
code=$?
check "종료 코드가 0이 아님 (실제: $code)" [ "$code" -ne 0 ]
check "남은 자식이 SIGTERM을 받음" [ "$(cat "$work/c1" 2>/dev/null)" = term ]

echo "(c) 정리에 2초가 걸리는 자식 → 끝날 때까지 기다린다"
bash -c "$script" supervise "bash $work/slow.sh $work/d1" "bash $work/steady.sh $work/d2" &
sup=$!
wait_started "$work/d1" "$work/d2"
begin=$(date +%s%N)
kill -TERM "$sup"
wait "$sup"
code=$?
elapsed_ms=$(( ($(date +%s%N) - begin) / 1000000 ))
check "종료 코드 0 (실제: $code)" [ "$code" -eq 0 ]
check "정리가 끝난 뒤에 종료 (걸린 시간 ${elapsed_ms}ms ≥ 1900ms)" [ "$elapsed_ms" -ge 1900 ]
check "느린 자식이 정리를 마침" [ "$(cat "$work/d1" 2>/dev/null)" = cleaned ]

echo "(d) 기다리는 중에 SIGTERM이 한 번 더 와도 자식을 버리고 끝나지 않는다"
bash -c "$script" supervise "bash $work/slow.sh $work/e1" "bash $work/steady.sh $work/e2" &
sup=$!
wait_started "$work/e1" "$work/e2"
kill -TERM "$sup"
sleep 0.5
kill -TERM "$sup"
wait "$sup"
code=$?
check "종료 코드 0 (실제: $code)" [ "$code" -eq 0 ]
check "느린 자식이 정리를 마침" [ "$(cat "$work/e1" 2>/dev/null)" = cleaned ]

if [ "$failures" -ne 0 ]; then
  echo "감시 스크립트 검사 실패: ${failures}건"
  exit 1
fi
echo "감시 스크립트 검사 통과"
