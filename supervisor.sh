#!/usr/bin/env bash
# Supervisor do bot: mantém o processo rodando e reinicia automaticamente se cair.
set -u
cd "$(dirname "$0")"

PY=".venv/bin/python"
if [ ! -x "$PY" ]; then
  PY="python3"
fi

# Garante um único supervisor rodando por vez.
exec 9>".supervisor.lock"
if ! flock -n 9; then
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] Supervisor já está rodando."
  exit 0
fi

STOP=0
CHILD_PID=""
SLEEP_PID=""

log() {
  local line
  line="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
  echo "$line"
  echo "$line" >> supervisor.log
}

cleanup_files() {
  rm -f bot.pid bot_child.pid .supervisor.pid
}

stop_child() {
  if [ -n "$CHILD_PID" ] && kill -0 "$CHILD_PID" 2>/dev/null; then
    kill "$CHILD_PID" 2>/dev/null || true
    for _ in $(seq 1 40); do
      kill -0 "$CHILD_PID" 2>/dev/null || break
      sleep 0.25
    done
    if kill -0 "$CHILD_PID" 2>/dev/null; then
      kill -9 "$CHILD_PID" 2>/dev/null || true
    fi
    wait "$CHILD_PID" 2>/dev/null || true
  fi
}

on_signal() {
  STOP=1
  if [ -n "$SLEEP_PID" ] && kill -0 "$SLEEP_PID" 2>/dev/null; then
    kill "$SLEEP_PID" 2>/dev/null || true
  fi
}

trap on_signal TERM INT

echo "$$" > bot.pid
echo "$$" > .supervisor.pid
log "Supervisor iniciado (PID $$)."

FAILS=0
while [ "$STOP" -eq 0 ]; do
  START_TS=$(date +%s)

  "$PY" bot.py >> bot.log 2>&1 9>&- &
  CHILD_PID=$!
  echo "$CHILD_PID" > bot_child.pid
  log "Bot iniciado (PID $CHILD_PID)."

  wait "$CHILD_PID"
  CODE=$?

  if [ "$STOP" -eq 1 ]; then
    stop_child
    rm -f bot_child.pid
    CHILD_PID=""
    break
  fi

  rm -f bot_child.pid
  CHILD_PID=""
  ELAPSED=$(( $(date +%s) - START_TS ))

  if [ "$ELAPSED" -lt 30 ]; then
    FAILS=$((FAILS + 1))
    DELAY=$((FAILS * 2))
    if [ "$DELAY" -gt 30 ]; then
      DELAY=30
    fi
  else
    FAILS=0
    DELAY=3
  fi

  log "Bot encerrou (código $CODE) após ${ELAPSED}s; reiniciando em ${DELAY}s."
  sleep "$DELAY" &
  SLEEP_PID=$!
  wait "$SLEEP_PID" 2>/dev/null || true
  SLEEP_PID=""
done

stop_child
cleanup_files
log "Supervisor encerrado."
