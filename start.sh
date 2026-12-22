#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f .env ]; then
  echo "Arquivo .env não encontrado. Rode ./setup.sh primeiro."
  exit 1
fi

TERMUX_HOME="/data/data/com.termux/files/home"
STOP_FLAG="$TERMUX_HOME/.vip-bot-stop"

is_running() {
  [ -f bot.pid ] || return 1
  local pid
  pid="$(cat bot.pid 2>/dev/null || true)"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  ps -p "$pid" -o args= 2>/dev/null | grep -q 'supervisor\.sh' || return 1
  return 0
}

if is_running; then
  echo "Bot já está rodando (PID $(cat bot.pid))."
  exit 0
fi

# Remove pedido de parada, se houver.
if [ -d "$TERMUX_HOME" ]; then
  rm -f "$STOP_FLAG"
fi

# Se o serviço 24h do Termux estiver ativo, ele inicia o container sozinho.
if ps -ef 2>/dev/null | grep -F 'vip-bot-service.sh --loop' | grep -v grep >/dev/null 2>&1; then
  echo "Solicitando início ao serviço 24h..."
  for _ in $(seq 1 80); do
    if is_running; then
      break
    fi
    sleep 0.25
  done
  if is_running; then
    echo "Bot iniciado pelo serviço 24h (PID $(cat bot.pid)). Log: bot.log"
    exit 0
  fi
  echo "O serviço 24h não iniciou a tempo; iniciando localmente..."
fi

rm -f bot.pid bot_child.pid .supervisor.pid
setsid nohup ./supervisor.sh >/dev/null 2>&1 < /dev/null &
sleep 0.5

for _ in $(seq 1 40); do
  if is_running; then
    break
  fi
  sleep 0.25
done

if is_running; then
  echo "Bot iniciado em segundo plano (PID $(cat bot.pid)). Log: bot.log"
else
  echo "Falha ao iniciar o bot. Últimas linhas do log:"
  tail -n 20 supervisor.log 2>/dev/null || true
  tail -n 20 bot.log 2>/dev/null || true
  rm -f bot.pid bot_child.pid .supervisor.pid
  exit 1
fi
