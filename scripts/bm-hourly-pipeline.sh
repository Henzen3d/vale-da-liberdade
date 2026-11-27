#!/bin/bash
# ==============================================================================
# BM HOURLY PIPELINE RUNNER (Brasil e Mundo)
# ==============================================================================
# SEPARAÇÃO DE AMBIENTES VIRTUAIS (CANÔNICO - NÃO ALTERAR SEM TESTE):
# 1) HERMES_PY  (/home/osmar/.hermes/hermes-agent/venv/bin/python3)
#    -> bm_monitor.py + bm_pipeline.py (feed RSS, LLM, TTS, áudio)
# 2) PROJECT_PY (/home/osmar/web-jornal-vale-da-liberdade/.venv/bin/python3)
#    -> bm_mockup_video.py (Playwright, renderizador de vídeo, upload YT)
# Não unificar os venvs. Pacote novo vai no interpretador do braço que o usa.
# Falha do vídeo NÃO derruba o process-queue (áudio continua saindo).
#
# Hermes mata no_agent no cron.script_timeout_seconds (default 3600s).
# TTS (~30–40 min) + mockup (~25–40 min) no mesmo tick passam disso.
# Orçamento: áudio primeiro; mockup só se sobrar >= MOCKUP_MIN segundos.
# Este arquivo é a fonte canônica. Copiar para ~/.hermes/scripts/ após editar.
# ==============================================================================

set -u

WORK_DIR="${WORK_DIR:-/home/osmar/web-jornal-vale-da-liberdade}"
HERMES_PY="${HERMES_PY:-/home/osmar/.hermes/hermes-agent/venv/bin/python3}"
PROJECT_PY="${PROJECT_PY:-$WORK_DIR/.venv/bin/python3}"
LOG_DIR="${LOG_DIR:-$WORK_DIR/logs}"
MOCKUP_LOCK="${MOCKUP_LOCK:-/tmp/vale-bm-mockup.lock}"

# 3300s = 55 min. Folga antes do kill do Hermes (hourly self-caps mesmo se o daily for 7200s).
BUDGET_S="${BUDGET_S:-3300}"
QUEUE_MIN_S="${QUEUE_MIN_S:-60}"
MOCKUP_MIN_S="${MOCKUP_MIN_S:-900}"

cd "$WORK_DIR"
mkdir -p "$LOG_DIR"

# Load environment variables for the project (same as cron-wrapper.sh)
if [ -f "$WORK_DIR/.env" ]; then
  set -a
  # shellcheck disable=SC1090
  source "$WORK_DIR/.env"
  set +a
fi

# ------------------------------------------------------------------------------
# BLINDAGEM: Validar interpretadores Python antes de usar
# Se HERMES_PY sumiu (update do Hermes Agent, venv recriado), faz fallback para
# PROJECT_PY. Sem Python válido, aborta com mensagem clara em vez de erro críptico.
# ------------------------------------------------------------------------------
if [[ ! -x "$HERMES_PY" ]]; then
  echo "WARN: HERMES_PY não encontrado ou não-executável: $HERMES_PY" >&2
  if [[ -x "$PROJECT_PY" ]]; then
    echo "WARN: Usando fallback PROJECT_PY=$PROJECT_PY para monitor+pipeline" >&2
    HERMES_PY="$PROJECT_PY"
  else
    echo "FATAL: Nenhum Python válido encontrado (HERMES_PY=$HERMES_PY, PROJECT_PY=$PROJECT_PY)" >&2
    exit 1
  fi
fi

echo "[bm-hourly] $(date '+%F %T') HERMES_PY=$HERMES_PY PROJECT_PY=$PROJECT_PY" >&2

START_S=$(date +%s)
remain() {
  echo $(( BUDGET_S - ($(date +%s) - START_S) ))
}

# ------------------------------------------------------------------------------
# ETAPA 1: Monitor RSS ANCAPSU -> Fila de episódios (Ambiente Hermes)
# ------------------------------------------------------------------------------
set +e
"$HERMES_PY" scripts/bm_monitor.py >> "$LOG_DIR/bm-monitor.log" 2>&1
MONITOR_RC=$?
set -e
if [[ "$MONITOR_RC" -ne 0 ]]; then
  echo "WARN: bm_monitor exit $MONITOR_RC" >&2
fi

# ------------------------------------------------------------------------------
# ETAPA 2: Processamento da Fila (Áudio / Metadados / Site) (Ambiente Hermes)
# ------------------------------------------------------------------------------
QUEUE_RC=0
QUEUE_STATUS="ok"
LEFT=$(remain)
HOURLY_LOG="$LOG_DIR/bm-hourly.log"
if [[ "$LEFT" -lt "$QUEUE_MIN_S" ]]; then
  QUEUE_STATUS="skipped_budget"
  echo "WARN: sem tempo para process-queue (restam ${LEFT}s) — próximo tick" | tee -a "$HOURLY_LOG" >&2
else
  TICK_LOG=$(mktemp)
  set +e
  timeout --kill-after=30s "${LEFT}s" "$HERMES_PY" scripts/bm_pipeline.py process-queue --max 1 >"$TICK_LOG" 2>&1
  QUEUE_RC=$?
  set -e
  cat "$TICK_LOG" >> "$HOURLY_LOG"
  if [[ "$QUEUE_RC" -eq 124 || "$QUEUE_RC" -eq 137 ]]; then
    QUEUE_STATUS="budget_timeout"
    echo "WARN: process-queue parado no orçamento Hermes (timeout rc=$QUEUE_RC) — próximo tick retoma" | tee -a "$HOURLY_LOG" >&2
    QUEUE_RC=0
  elif [[ "$QUEUE_RC" -ne 0 ]]; then
    QUEUE_STATUS="error"
    echo "WARN: process-queue falhou (exit $QUEUE_RC)" | tee -a "$HOURLY_LOG" >&2
  elif grep -q 'Limite de tentativas excedido' "$TICK_LOG"; then
    QUEUE_STATUS="exhausted"
  elif grep -qE 'restantes_pendentes=[1-9]' "$TICK_LOG"; then
    QUEUE_STATUS="pending_budget"
  else
    QUEUE_STATUS="finished"
  fi
  echo "[bm-hourly] queue_status=$QUEUE_STATUS queue_rc=$QUEUE_RC" >> "$HOURLY_LOG"
  # Telegram (no_agent) recebe só este recorte. Passo a passo fica em logs/bm-hourly.log.
  if grep -qE 'Processando:|Pipeline concluído|Duplicata descartada|Resumo da rodada|Limite de tentativas excedido|❌ |FALHA' "$TICK_LOG"; then
    grep -E '📋 |🎬 Processando|✅ Pipeline concluído|⏭️  Duplicata descartada|📊 Resumo da rodada|❌ |⏳ |✅ .+ vídeo\(s\) processado' "$TICK_LOG" | head -20
  fi
  rm -f "$TICK_LOG"
fi

# ------------------------------------------------------------------------------
# ETAPA 3: Renderização de Vídeo Mockup & Upload YouTube (Ambiente Projeto)
# Pausa: arquivo .pause-youtube-video na raiz do projeto. Não apagar até o canal voltar.
# ------------------------------------------------------------------------------
LEFT=$(remain)
if [[ -f "$WORK_DIR/.pause-youtube-video" ]]; then
  echo "WARN: produção de vídeo pausada ($(tr '\n' ' ' < "$WORK_DIR/.pause-youtube-video")) — pulando mockup/upload" | tee -a "$HOURLY_LOG" >&2
elif [[ ! -x "$PROJECT_PY" ]]; then
  echo "WARN: venv do projeto sem python ($PROJECT_PY nao encontrado) — pulando video mockup" | tee -a "$HOURLY_LOG" >&2
elif [[ "$LEFT" -lt "$MOCKUP_MIN_S" ]]; then
  echo "WARN: pulando mockup nesta rodada (restam ${LEFT}s < ${MOCKUP_MIN_S}s) — próximo tick" | tee -a "$HOURLY_LOG" >&2
else
  # GUARD: nunca rodar 2 mockups em paralelo (mesmo work dir/output → conflito de webm).
  # Aquisição única sem espera mantida durante toda a execução do vídeo.
  set +e
  (
    flock -n 9 || exit 75
    timeout --kill-after=30s "${LEFT}s" "$PROJECT_PY" scripts/bm_mockup_video.py --pending --upload --privacy public --max 1 --days 2
  ) 9>"$MOCKUP_LOCK" >>"$HOURLY_LOG" 2>&1
  VIDEO_RC=$?
  set -e
  if [[ "$VIDEO_RC" -eq 75 ]]; then
    echo "WARN: outro bm_mockup_video já em execução (lock $MOCKUP_LOCK ocupado) — pulando nesta rodada (fila audio status=$QUEUE_STATUS rc=$QUEUE_RC)" | tee -a "$HOURLY_LOG" >&2
  elif [[ "$VIDEO_RC" -eq 124 || "$VIDEO_RC" -eq 137 ]]; then
    echo "WARN: bm_mockup_video parado no orçamento Hermes (timeout rc=$VIDEO_RC, fila audio status=$QUEUE_STATUS rc=$QUEUE_RC)" | tee -a "$HOURLY_LOG" >&2
  elif [[ "$VIDEO_RC" -ne 0 ]]; then
    echo "WARN: bm_mockup_video falhou exit $VIDEO_RC (fila audio status=$QUEUE_STATUS rc=$QUEUE_RC)" | tee -a "$HOURLY_LOG" >&2
  fi
fi

exit "$QUEUE_RC"
