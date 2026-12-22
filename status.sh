#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [ -f bot.pid ]; then
  PID="$(cat bot.pid 2>/dev/null || true)"
  if [[ "$PID" =~ ^[0-9]+$ ]] && kill -0 "$PID" 2>/dev/null \
    && ps -p "$PID" -o args= 2>/dev/null | grep -q 'supervisor\.sh'; then
    echo "Bot RODANDO (supervisor PID $PID)."
    if [ -f bot_child.pid ]; then
      CHILD="$(cat bot_child.pid 2>/dev/null || true)"
      if [[ "$CHILD" =~ ^[0-9]+$ ]] && kill -0 "$CHILD" 2>/dev/null; then
        echo "Processo do bot: PID $CHILD"
      fi
    fi
    if [ -f supervisor.log ]; then
      echo "Último evento do supervisor:"
      tail -n 2 supervisor.log 2>/dev/null || true
    fi
    echo "Últimas linhas do log:"
    tail -n 8 bot.log 2>/dev/null || true
    exit 0
  fi
fi

echo "Bot PARADO."
if [ -f bot.pid ]; then
  echo "(bot.pid antigo encontrado; use ./start.sh para iniciar)"
fi
