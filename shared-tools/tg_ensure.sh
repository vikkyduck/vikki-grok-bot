#!/bin/bash
# Идемпотентный автоподъем (новый файл 02.12.2026, Варвар; 06.12.2026: ключи в файл, починка блокировок, --restart).
# Cron/systemd/supervisor на коробке нет: после перезагрузки или замены коробки сами процессы не поднимутся.
# Первая строка каждой рутины и любой сессии бота: bash /workspace/shared-tools/tg_ensure.sh (безопасно сколько угодно раз).
# 1) Сохраняет ключи из env этой сессии в файл секретов (box_env.py save, права 600, значения не печатаются).
#    Фоновые процессы берут ключи из этого файла при каждом запуске, поэтому новый ключ из настроек Grok
#    доходит до них без перезапуска бокса.
# 2) Сторож жив - больше ничего не делает. Нет - поднимает сборщик, цикл обхода и сторожа.
#    Если сторожа нет, а его блокировку держат старые процессы (так было до 06.12: дети наследовали блокировку),
#    останавливает их и поднимает все заново. Раньше в этом случае скрипт писал "watchdog started", а сторож не стартовал.
# --restart: остановить сторожа, цикл обхода и сборщик и поднять заново (после выкладки кода, tg_deploy.sh делает это сам).
# --stop: только остановить все три (откат выкладки).
# Лог: logs/ensure.log
cd "$(dirname "$0")" || exit 1
mkdir -p logs state
PY=./pyenv/bin/python; [ -x "$PY" ] || PY=python3
LOCKS="state/tg_watchdog.lock state/tg_poll_loop.lock state/tg_supervisor.lock state/tg_collector.lock"
log() { echo "$(date '+%F %T') ensure: $*" >> logs/ensure.log; }
lock_free() { flock -n "$1" true 2>/dev/null; }
watchdog_alive() { pgrep -f 'tg_watchdog\.sh' >/dev/null 2>&1 && ! lock_free state/tg_watchdog.lock; }

holders() {  # pid процессов, у которых открыт файл блокировки (Linux /proc): осиротевшие sleep и прочее
  local target
  target=$(readlink -f "$1" 2>/dev/null) || return 0
  find /proc/[0-9]*/fd -maxdepth 1 -lname "$target" 2>/dev/null | cut -d/ -f3 | sort -u | grep -vx "$$"
}

stop_all() {
  local pid i l p busy
  log "stop all ($1)"
  for pid in $(pgrep -f 'tg_watchdog\.sh'); do kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null; done
  pid=$(pgrep -f 'tg_poll_loop\.sh' | head -n 1)
  if [ -n "$pid" ]; then kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null; fi
  ./tg_bot_run.sh stop >/dev/null 2>&1
  for i in 1 2 3 4 5 6 7 8 9 10 11 12; do
    busy=""
    for l in $LOCKS; do lock_free "$l" || busy="$busy $l"; done
    [ -z "$busy" ] && return 0
    if [ "$i" -ge 3 ]; then
      for l in $busy; do for p in $(holders "$l"); do kill -TERM "$p" 2>/dev/null; done; done
    fi
    sleep 1
  done
  log "stop all: still held:$busy"
  echo "WARNING: still held:$busy"
  return 1
}

# 1) ключи этой сессии -> файл секретов
"$PY" box_env.py save >> logs/ensure.log 2>&1 || log "secrets save failed (box_env.py)"

if [ "$1" = "--stop" ]; then   # только остановить (откат выкладки, ручной разбор), сторож не поднимется до следующего запуска
  exec 8>state/tg_ensure.lock; flock -w 60 8 || { echo "ensure already running"; exit 1; }
  stop_all "--stop" && echo "stopped"; exit $?
fi
restart=0; [ "$1" = "--restart" ] && restart=1
if [ "$restart" = 0 ] && watchdog_alive; then echo "watchdog alive"; exit 0; fi

exec 8>state/tg_ensure.lock
if [ "$restart" = 1 ]; then flock -w 60 8; else flock -n 8; fi || { echo "ensure already running"; exit 0; }
if [ "$restart" = 0 ] && watchdog_alive; then echo "watchdog alive"; exit 0; fi

if [ "$restart" = 1 ]; then
  stop_all "--restart"
elif ! lock_free state/tg_watchdog.lock; then
  stop_all "no watchdog, but its lock is held by leftover processes"
fi

if [ -z "$TG_EVA_READER_BOT_TOKEN" ] && ! "$PY" box_env.py has TG_EVA_READER_BOT_TOKEN 2>/dev/null; then
  log "NO TOKEN in env and in the secrets file, cannot start"
  echo "ERROR: no TG_EVA_READER_BOT_TOKEN in env or in the secrets file"; exit 1
fi

# 2) поднимаем по порядку сами, чтобы сторож на первом круге не слал Вике тревогу о плановом запуске
export BOX_SECRETS_PREFER_FILE=1   # фоновым процессам главнее файл секретов: их env устареет
log "starting collector, poll loop, watchdog"
lock_free state/tg_supervisor.lock && ./tg_bot_run.sh start >> logs/ensure.log 2>&1 8>&-
if lock_free state/tg_poll_loop.lock; then nohup setsid ./tg_poll_loop.sh >/dev/null 2>&1 < /dev/null 8>&- & fi
nohup setsid ./tg_watchdog.sh >/dev/null 2>&1 < /dev/null 8>&- &
sleep 3
if ! watchdog_alive; then
  log "watchdog did not start"
  echo "ERROR: watchdog did not start, see logs/ensure.log and logs/watchdog.log"; exit 1
fi
echo "watchdog started"
if [ "$restart" = 1 ]; then
  for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    line=$(./tg_bot_run.sh status 2>/dev/null 8>&- | head -n 1)
    case "$line" in OK*) break ;; esac
    sleep 3
  done
  echo "collector: ${line:-нет ответа health}"
  case "$line" in OK*) ;; *) exit 2 ;; esac
fi
