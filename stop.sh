#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

TERMUX_HOME="/data/data/com.termux/files/home"
if [ -d "$TERMUX_HOME" ]; then
  touch "$TERMUX_HOME/.vip-bot-stop"
fi

CHILD_PID=""
if [ -f bot_child.pid ]; then
  CHILD_PID="$(cat bot_child.pid 2>/dev/null || true)"
fi

if [ ! -f bot.pid ]; then
  echo "O bot não está rodando por este script (bot.pid não encontrado)."
  exit 0
fi

PID="$(cat bot.pid 2>/dev/null || true)"
if [[ "$PID" =~ ^[0-9]+$ ]] && kill -0 "$PID" 2>/dev/null; then
  kill "$PID" 2>/dev/null || true
  for _ in $(seq 1 40); do
    if ! kill -0 "$PID" 2>/dev/null; then
      break
    fi
    sleep 0.25
  done
  if kill -0 "$PID" 2>/dev/null; then
    kill -9 "$PID" 2>/dev/null || true
  fi
  echo "Bot parado (PID $PID)."
else
  echo "O processo $PID não estava rodando."
fi

if [[ "$CHILD_PID" =~ ^[0-9]+$ ]] && kill -0 "$CHILD_PID" 2>/dev/null; then
  kill "$CHILD_PID" 2>/dev/null || true
  for _ in $(seq 1 20); do
    if ! kill -0 "$CHILD_PID" 2>/dev/null; then
      break
    fi
    sleep 0.25
  done
  if kill -0 "$CHILD_PID" 2>/dev/null; then
    kill -9 "$CHILD_PID" 2>/dev/null || true
  fi
fi

rm -f bot.pid bot_child.pid .supervisor.pid
