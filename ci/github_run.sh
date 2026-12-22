#!/usr/bin/env bash
# Execução do bot no GitHub Actions:
# - restaura o banco criptografado do branch bot-state;
# - roda o polling por até RUN_SECONDS (padrão 5h40, abaixo do limite de 6h do GitHub);
# - reinicia o bot dentro do mesmo job se ele cair antes do prazo;
# - sincroniza o banco criptografado de volta no branch bot-state.
set -euo pipefail
cd "$(dirname "$0")/.."

PY=".venv/bin/python"
if [ ! -x "$PY" ]; then
  PY="python3"
fi

STATE_BRANCH="${STATE_BRANCH:-bot-state}"
STATE_FILE="bot-state.enc"
RUN_SECONDS="${RUN_SECONDS:-20400}" # 5h40
SYNC_INTERVAL="${SYNC_INTERVAL:-30}"
REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || (cd .. && pwd))"
export GIT_TERMINAL_PROMPT=0

log() {
  echo "[$(date -u '+%Y-%m-%d %H:%M:%S') UTC] $*"
}

# ---------------------------------------------------------------------------
# Restaura o estado persistente do branch bot-state (se existir)
# ---------------------------------------------------------------------------
mkdir -p data

set +e
git -C "$REPO_ROOT" ls-remote --exit-code --heads origin "refs/heads/$STATE_BRANCH" >/dev/null 2>&1
LS_RC=$?
set -e

if [ "$LS_RC" -eq 0 ]; then
  log "Baixando estado salvo do branch $STATE_BRANCH..."
  git -C "$REPO_ROOT" fetch --quiet --depth=1 origin \
    "refs/heads/$STATE_BRANCH:refs/remotes/origin/$STATE_BRANCH"
  TMP_ENC="$(mktemp)"
  git -C "$REPO_ROOT" show "refs/remotes/origin/$STATE_BRANCH:$STATE_FILE" > "$TMP_ENC"
  "$PY" ci/github_state.py restore "$TMP_ENC" data/bot.db
  rm -f "$TMP_ENC"
  log "Estado restaurado."
elif [ "$LS_RC" -eq 2 ]; then
  log "Sem estado salvo ainda; iniciando com banco novo."
  rm -f data/bot.db data/bot.db-wal data/bot.db-shm
else
  log "ERRO: não foi possível consultar o estado remoto (git ls-remote código $LS_RC)."
  exit 1
fi

# ---------------------------------------------------------------------------
# Sincroniza o estado criptografado no branch bot-state
# ---------------------------------------------------------------------------
LAST_STATE_HASH=""

sync_state() {
  local attempt tmp_enc state_hash blob tree commit
  for attempt in 1 2 3; do
    tmp_enc="$(mktemp)"
    if ! state_hash="$("$PY" ci/github_state.py snapshot data/bot.db "$tmp_enc")"; then
      rm -f "$tmp_enc"
      log "Aviso: falha ao gerar snapshot do banco (tentativa $attempt)."
      sleep 2
      continue
    fi
    if [ "$state_hash" = "$LAST_STATE_HASH" ]; then
      rm -f "$tmp_enc"
      return 0
    fi

    blob="$(git -C "$REPO_ROOT" hash-object -w "$tmp_enc")"
    tree="$(printf '100644 blob %s\t%s\n' "$blob" "$STATE_FILE" | git -C "$REPO_ROOT" mktree)"
    commit="$(
      git -C "$REPO_ROOT" \
        -c user.name="github-actions[bot]" \
        -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
        commit-tree "$tree" -m "bot state $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    )"
    if git -C "$REPO_ROOT" push --quiet --force origin "$commit:refs/heads/$STATE_BRANCH"; then
      LAST_STATE_HASH="$state_hash"
      rm -f "$tmp_enc"
      log "Estado salvo no GitHub (hash ${state_hash:0:12})."
      return 0
    fi
    rm -f "$tmp_enc"
    log "Aviso: falha ao enviar estado ao GitHub (tentativa $attempt)."
    sleep 2
  done
  return 1
}

# ---------------------------------------------------------------------------
# Roda o bot com encerramento gracioso, auto-reinício e sincronização
# ---------------------------------------------------------------------------
STOP=0
SLEEP_PID=""
BOT_PID=""
FAILS=0
FAILED=0

on_signal() {
  STOP=1
  if [ -n "$SLEEP_PID" ] && kill -0 "$SLEEP_PID" 2>/dev/null; then
    kill "$SLEEP_PID" 2>/dev/null || true
  fi
}
trap on_signal TERM INT

interruptible_sleep() {
  local secs="$1"
  sleep "$secs" &
  SLEEP_PID=$!
  wait "$SLEEP_PID" 2>/dev/null || true
  SLEEP_PID=""
}

DEADLINE=$(( $(date +%s) + RUN_SECONDS ))

while [ "$STOP" -eq 0 ] && [ "$(date +%s)" -lt "$DEADLINE" ]; do
  log "Iniciando bot (limite desta execução: ${RUN_SECONDS}s)..."
  "$PY" -u bot.py >> bot.log 2>&1 &
  BOT_PID=$!
  STARTED_AT=$(date +%s)

  # Aguarda o banco existir e mostra as primeiras linhas do log no Actions.
  for _ in $(seq 1 40); do
    [ -f data/bot.db ] && break
    kill -0 "$BOT_PID" 2>/dev/null || break
    sleep 0.25
  done
  sleep 2
  tail -n 6 bot.log 2>/dev/null || true

  while [ "$STOP" -eq 0 ] && kill -0 "$BOT_PID" 2>/dev/null; do
    if [ "$(date +%s)" -ge "$DEADLINE" ]; then
      STOP=1
      break
    fi
    if ! sync_state; then
      log "Aviso: estado ainda não sincronizado; tentando novamente no próximo ciclo."
    fi

    NOW=$(date +%s)
    if [ "$NOW" -ge "$DEADLINE" ]; then
      STOP=1
      break
    fi
    REMAIN=$((DEADLINE - NOW))
    STEP=$SYNC_INTERVAL
    if [ "$REMAIN" -lt "$STEP" ]; then
      STEP="$REMAIN"
    fi
    if [ "$STEP" -gt 0 ]; then
      interruptible_sleep "$STEP"
    fi
  done

  if kill -0 "$BOT_PID" 2>/dev/null; then
    log "Encerrando bot (SIGTERM) para handoff..."
    kill -TERM "$BOT_PID" 2>/dev/null || true
    for _ in $(seq 1 80); do
      kill -0 "$BOT_PID" 2>/dev/null || break
      sleep 0.25
    done
    if kill -0 "$BOT_PID" 2>/dev/null; then
      log "Bot não encerrou a tempo; enviando SIGKILL."
      kill -KILL "$BOT_PID" 2>/dev/null || true
    fi
  fi

  set +e
  wait "$BOT_PID" 2>/dev/null
  BOT_CODE=$?
  set -e
  BOT_PID=""
  RAN=$(( $(date +%s) - STARTED_AT ))
  log "Bot encerrado (código $BOT_CODE após ${RAN}s)."

  if [ "$STOP" -eq 1 ] || [ "$(date +%s)" -ge "$DEADLINE" ]; then
    break
  fi

  # O bot saiu sozinho antes do prazo: tenta novamente no mesmo job.
  if [ "$RAN" -lt 15 ]; then
    FAILS=$((FAILS + 1))
  else
    FAILS=0
  fi
  log "Bot saiu antes do previsto; reiniciando (falhas seguidas: $FAILS)."
  if [ "$FAILS" -ge 3 ]; then
    log "ERRO: o bot está encerrando repetidamente com erro; abortando o job."
    FAILED=1
    break
  fi
  interruptible_sleep 5
done

if ! sync_state; then
  log "ERRO: não foi possível salvar o estado final no GitHub."
  exit 1
fi
if [ "$FAILED" -eq 1 ]; then
  exit 1
fi
log "Execução concluída; próximo job agendado assume o bot."
exit 0
